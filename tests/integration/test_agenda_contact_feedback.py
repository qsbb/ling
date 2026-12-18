"""Native quote, consent, delivery evidence and semantic response remain separate."""

from datetime import UTC, datetime, timedelta
from types import SimpleNamespace

import pytest
from connectors.onebot.connector import OneBotV11Connector
from connectors.onebot.settings import OneBotConfig

from ling.domains.consent.service import ConsentService
from ling.infra.db import session_scope
from ling.infra.models import (
    ActorAccount,
    ConnectorInstance,
    DeliveryReceiptRow,
    IdempotencyKey,
    Message,
    Operation,
    ProactiveOpportunity,
    Subject,
    Window,
)
from ling.kernel.agenda_contact_feedback import (
    classify_contact_feedback,
    record_native_contact_feedback,
    verified_contact_feedback,
)
from ling.kernel.bridge import PLATFORM_MESSAGE_ID_SCOPE, InboundBridge
from ling.kernel.scheduled_contact import _recipient

pytestmark = pytest.mark.w0_web
SUBJECT, OTHER, IDS = "evidence_friend", "other_person", ("window_feedback", "window_other")
QUOTE = "42891742"


async def _seed(env, *, channel="onebot", receipt_state="sent"):
    # The receiver's statement is after the contact opportunity expired, not
    # before its actual delivery. An expired opportunity must not resend.
    now = datetime.now(UTC) - timedelta(seconds=1)
    async with session_scope() as db:
        people = [Subject(id=person, display_name=person) for person in (SUBJECT, OTHER)]
        db.add(ConnectorInstance(scope=channel, instance_id="feedback", display_name="synthetic feedback"))
        db.add_all(people)
        await db.flush()
        for idx, person in enumerate(people):
            account = str(8000 + idx)
            db.add(ActorAccount(
                id=f"proof_{idx}", connector_instance="qa", external_account_id=account,
                subject_id=person.id, proof="proven",
            ))
            window = Window(
                id=IDS[idx], actor_id=env.settings.actor_id, persona_id=env.settings.persona_id,
                subject_id=person.id, channel=channel, visibility="subject_private",
                connector_window_ref=f"qa:private:{account}", platform_account_ref="2000",
                origin_status="known", origin_scope=channel, origin_instance_id="feedback",
            )
            db.add(window)
            if idx == 0:
                grant = await ConsentService(db).grant(subject_id=person.id, scope="proactive_contact")
                recipient = _recipient(window, person, grant.revision, None)
                db.add(ProactiveOpportunity(
                    id="ask-card", actor_id=env.settings.actor_id, subject_id=person.id, kind="schedule_contact",
                    reason_code="schedule_contact", reason="想借一张卡", target_window_id=window.id,
                    source_event_id="agenda-plan:concrete",
                    source_target_fingerprint=recipient.fingerprint, source_consent_revision=grant.revision,
                    state="sent", delivery_operation_id="native-send", delivery_state=receipt_state,
                    created_at=now - timedelta(hours=4), sent_at=now - timedelta(hours=3),
                    not_before=now - timedelta(hours=4), expires_at=now - timedelta(hours=2),
                ))
                db.add(Operation(
                    id="native-send", kind="delivery", actor_id=env.settings.actor_id, subject_id=person.id,
                    payload={"source": "proactive", "opportunity_id": "ask-card", "target_window_id": window.id},
                ))
                db.add(DeliveryReceiptRow(
                    id="native-proof", channel=channel, operation_id="native-send",
                    state=receipt_state, platform_message_id=QUOTE, observed_at=now - timedelta(hours=3),
                ))
    return now


async def _reply(now, text, *, subject=SUBJECT, window_id=IDS[0], quote=QUOTE,
                 tag="reply", sequence=2, via_bridge=False, inbound_matches=True):
    async with session_scope() as db:
        window = await db.get(Window, window_id)
        source = Message(
            id=tag, window_id=window_id, sender_subject_id=subject, role="user",
            state="completed", text=text, sequence=sequence, created_at=now,
        )
        db.add(source)
        await db.flush()
        if via_bridge:
            connector = OneBotV11Connector(OneBotConfig(instance_id="qa", self_id="2000"))
            envelope = connector.normalize_inbound({
                "post_type": "message", "message_type": "private", "sub_type": "friend",
                "time": int(now.timestamp()), "message_id": 70001, "self_id": 2000, "user_id": 8000,
                "message": [{"type": "reply", "data": {"id": quote}}, {"type": "text", "data": {"text": text}}],
            })
            assert envelope.reply_to == quote and envelope.parts[0].text.strip() == text
            db.add(IdempotencyKey(
                id=f"map-{tag}", scope=PLATFORM_MESSAGE_ID_SCOPE, key=source.id,
                result_ref="70001" if inbound_matches else "not-that-envelope",
            ))
            await db.flush()
            owner = SimpleNamespace(_session=db, _actor_id=window.actor_id, _connector=connector)
            owner._platform_message_id = lambda env: InboundBridge._platform_message_id(owner, env)
            await InboundBridge._note_continuity_input(
                owner, window, SimpleNamespace(message_id=source.id), envelope, subject, text,
            )
        else:
            await record_native_contact_feedback(
                db, window=window, source=source, subject_id=subject, quoted_platform_id=quote, now=now,
            )


@pytest.mark.parametrize(("text", "expected", "channel"), [
    ("我明早给你带一张。", "promised", "onebot"),
    ("我不能借给你。", "declined", "onebot"),
    ("我已经把卡交给你了。", "fulfilled", "onebot"),
    ("[图片] 猫猫好可爱", "unrelated", "onebot"),
])
async def test_real_bridge_preserves_only_bound_semantic_feedback_as_of_next_day(web_env, text, expected, channel):
    now = await _seed(web_env, channel=channel)
    async with session_scope() as db:
        action = await db.get(ProactiveOpportunity, "ask-card")
        assert await verified_contact_feedback(db, action, now=now) == "unrelated"  # platform send only
    await _reply(now, text, via_bridge=True)
    async with session_scope() as db:
        action = await db.get(ProactiveOpportunity, "ask-card")
        assert action.state == "sent" and action.delivery_operation_id == "native-send"
        assert action.acknowledged_message_id == (None if expected == "unrelated" else "reply")
        assert await verified_contact_feedback(db, action, now=now + timedelta(days=1)) == expected


@pytest.mark.parametrize("case", ["wrong_quote", "wrong_subject", "wrong_window", "unknown_delivery", "revoked"])
async def test_exact_evidence_does_not_cross_identity_or_an_unproved_transport(web_env, case):
    now = await _seed(web_env, receipt_state="uncertain" if case == "unknown_delivery" else "sent")
    if case == "revoked":
        async with session_scope() as db:
            await ConsentService(db).revoke(subject_id=SUBJECT, scope="proactive_contact")
    await _reply(
        now, "我会借给你。", quote="other" if case == "wrong_quote" else QUOTE,
        subject=OTHER if case == "wrong_subject" else SUBJECT,
        window_id=IDS[1] if case == "wrong_window" else IDS[0],
    )
    async with session_scope() as db:
        action = await db.get(ProactiveOpportunity, "ask-card")
        assert action.acknowledged_message_id is None


async def test_bridge_does_not_borrow_quote_from_a_different_inbound_envelope(web_env):
    now = await _seed(web_env)
    await _reply(now, "我会借给你。", via_bridge=True, inbound_matches=False)
    async with session_scope() as db:
        action = await db.get(ProactiveOpportunity, "ask-card")
        assert action.acknowledged_message_id is None


async def test_no_overwrite_by_cat_or_replay_and_retracted_handoff_is_not_a_fact(web_env):
    now = await _seed(web_env)
    await _reply(now, "我答应借给你。")
    await _reply(now, "[图片] 猫猫", tag="cat", sequence=3)
    async with session_scope() as db:
        action = await db.get(ProactiveOpportunity, "ask-card")
        assert await verified_contact_feedback(db, action, now=now) == "promised"
    await _reply(now, "我已经把卡交给你了。", tag="handoff", sequence=4)
    await _reply(now, "我不能借给你。", tag="older", sequence=1)
    async with session_scope() as db:
        action = await db.get(ProactiveOpportunity, "ask-card")
        assert await verified_contact_feedback(db, action, now=now) == "fulfilled"
        source = await db.get(Message, "handoff")
        source.retracted_at = now + timedelta(seconds=1)
    async with session_scope() as db:
        action = await db.get(ProactiveOpportunity, "ask-card")
        assert await verified_contact_feedback(db, action, now=now + timedelta(days=1)) == "unrelated"


@pytest.mark.parametrize("text", ["你能说“我答应借给你”吗？", "如果我答应借给你", "我答应借给你吗？", "我明早给你带一张才怪。", "我已经拿到卡了。"])
def test_quote_conditional_question_and_wrong_holder_are_not_handovers(text):
    assert classify_contact_feedback(text) == "unrelated"
