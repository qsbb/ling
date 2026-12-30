"""From the actual owner-approved broadcast receipts to optional private Web delivery."""

from __future__ import annotations

import asyncio
import json
from datetime import UTC, datetime, timedelta

import pytest
from sqlalchemy import select

from ling import worker
from ling.domains.consent.service import ConsentService
from ling.domains.conversation.service import ConversationService
from ling.domains.memory.self_timeline import SelfTimelineService
from ling.infra.db import session_scope
from ling.infra.models import (
    ActivityRow,
    IdempotencyKey,
    Message,
    Operation,
    ProactiveOpportunity,
    SelfExperienceRow,
    Subject,
    Window,
)
from ling.models.router import StreamOutcome
from ling.ports.model import ModelChunk
from tests.integration.test_agenda_original_expression import (
    IDEA,
    ROUTE,
    SECRET,
    _environment,
)
from tests.integration.test_agenda_original_expression import WORDING as ORIGINAL_WORDING
from tests.integration.test_life_schedule_worker import ACTOR
from tests.integration.test_livestream import (
    CUSTOM,
    ROOM_CONFIG,
    RUNS,
    SOURCE,
    SOURCE_TOKEN,
    TOKEN,
    comment,
    peer_client,
    stage_body,
)
from tests.integration.test_proactive_dispatch_policy import _publish_dialogue
from tests.integration.test_scheduled_contact import _clock, _sent, contact_material

pytestmark = pytest.mark.w0_web
RECEIPT = "舞台和平台均已确认结束"
OUT = "我刚结束了一场公开直播。"


async def _public_broadcast(logged_in, monkeypatch, cut=None, *, multiple=False):
    await _environment(logged_in, monkeypatch)
    await _publish_dialogue(logged_in, {"quiet_start_minute": 0, "quiet_end_minute": 0})
    # A familiar, authorized original window. Its earlier conversation was
    # about a different topic and will never be read into either model call.
    async with session_scope() as db:
        prior = await ConversationService(db, actor_id=ACTOR).add_message(
            "b", role="user", sender_subject_id="friend", text="上周的公车改站了吗？",
        )
        conversation = await db.get_one(Message, prior.message_id)
        conversation.created_at = datetime.now(UTC) - timedelta(hours=3)
        conversation.attention_state, conversation.seen_at = "seen", datetime.now(UTC) - timedelta(hours=2)
        await ConsentService(db).revoke(subject_id=logged_in.subject_id, scope="proactive_contact")
        if multiple:
            db.add(Subject(id="friend_newest", display_name="最近联系的人"))
            await db.flush()
            db.add(Window(
                id="original-newest", actor_id=ACTOR, subject_id="friend_newest", channel="web",
                persona_id=logged_in.settings.persona_id, visibility="subject_private",
            ))
            await db.flush()
            await ConsentService(db).grant(subject_id="friend_newest", scope="proactive_contact")
            recent = await ConversationService(db, actor_id=ACTOR).add_message(
                "original-newest", role="user", sender_subject_id="friend_newest", text="另一人的私聊正文",
            )
            item = await db.get_one(Message, recent.message_id)
            item.created_at = datetime.now(UTC) - timedelta(hours=1)
            item.attention_state, item.seen_at = "seen", datetime.now(UTC) - timedelta(minutes=55)
    configured = await logged_in.client.put(
        f"{CUSTOM}/bili-live", json={**ROOM_CONFIG, "obs_control": True, "token": SOURCE_TOKEN},
    )
    assert configured.status_code == 200, configured.text
    opened = await logged_in.client.post(RUNS, json={
        "connector_id": "bili-live", "mode": "preview" if cut == "preview" else "broadcast",
    })
    assert opened.status_code == 201, opened.text
    run_id = opened.json()["id"]
    if cut == "preview":
        return datetime.now(UTC)
    async with (
        peer_client(logged_in, headers={"Authorization": f"Bearer {TOKEN}"}) as stage,
        peer_client(logged_in, headers={"Authorization": f"Bearer {SOURCE_TOKEN}"}) as source,
    ):
        async def status(**changes):
            response = await stage.post(f"{SOURCE}/stage", json=stage_body(run_id, **changes))
            assert response.status_code == 200, response.text
            return response.json()["action"]

        assert await status() == "start"
        assert await status(obs_active=True, control="started") == "hold"
        response = await source.post(f"{SOURCE}/events", json=comment(
            run_id, event_id="source-started", kind="live_start",
        ))
        assert response.json() == {"status": "accepted"}
        assert await status(obs_active=True, control="started") == "ready"
        response = await source.post(f"{SOURCE}/events", json=comment(run_id, text=SECRET))
        assert response.json()["status"] == "accepted"
        assert (await logged_in.client.post(f"{RUNS}/{run_id}/stop")).status_code == 200
        assert await status(obs_active=True) == "stop"
        assert await status(control="stopped") == "hold"
        if cut == "missing_platform_stop":
            return datetime.now(UTC)
        response = await source.post(f"{SOURCE}/events", json=comment(
            run_id, event_id="source-ended", kind="live_end",
        ))
        assert response.json() == {"status": "accepted"}
        assert await status() == "hold"
    async with session_scope() as db:
        shelf = SelfTimelineService(db, actor_id=ACTOR)
        (experience, activity), = await shelf.library_records(allow_actor_private=False)
        assert experience.visibility == activity.visibility == "public"
        assert activity.source_event_ids == [run_id]
        if cut == "experience_private":
            stored = await db.get_one(SelfExperienceRow, experience.id)
            stored.visibility = "actor_private"
        elif cut == "activity_private":
            stored = await db.get_one(ActivityRow, activity.id)
            stored.visibility = "actor_private"
        return activity.ended_at + timedelta(seconds=2)


PUBLIC_OLDER = "如果发布公开成果，愿意先告诉不一定是最近聊过的小雨。"
PUBLIC_NEWER = "公开成果愿意先告诉这次认识里最近联系的人。"
PERSONA_SECRET = "仅所有者可见的人设绝不进入公开选择。"


async def _public_persona(logged_in, *, prefer_newer=False):
    from tests.integration.test_persona_profiles import _activate, _draft, _publish, _save

    client = logged_in.client
    path, draft = await _draft(client, display_name="公开创作者")
    draft = await _save(client, path, draft, [
        {"id": "shared", "text": PUBLIC_NEWER if prefer_newer else PUBLIC_OLDER,
         "section": "relationships", "audience": "shared"},
        {"id": "private", "text": PERSONA_SECRET, "section": "relationships", "audience": "owner"},
    ])
    await _activate(client, await _publish(client, path, draft))


class _ResultRouter:
    def __init__(self, *, result="pick"):
        self.calls = []
        self.choice = result
        self.choices = []

    async def stream(self, _config, *, messages, **_kwargs):
        body = contact_material(messages) or json.loads(messages[-1].content)
        self.calls.append("\n".join(message.content for message in messages))
        if body.get("mode") == "public_contact_choose":
            self.choices.append(body)
            labels = {card.get("称呼"): alias for alias, card in body["recipients"].items()}
            assert set(labels) == {"小雨", "最近联系的人"}
            assert all(card["近来在原私聊有过已见互动"] for card in body["recipients"].values())
            if self.choice == "revoke":
                async with session_scope() as db:
                    await ConsentService(db).revoke(subject_id="friend", scope="proactive_contact")
            assert PERSONA_SECRET not in body["persona"]
            if self.choice == "prefer_newer":
                assert PUBLIC_NEWER in body["persona"] and PUBLIC_OLDER not in body["persona"]
                selected = labels["最近联系的人"]
            else:
                assert PUBLIC_OLDER in body["persona"] and PUBLIC_NEWER not in body["persona"]
                selected = labels["小雨"]
            answer = {"decision": "draft", "recipient": "p999" if self.choice == "invalid" else selected}
            if self.choice == "pass":
                answer = {"decision": "pass"}
        elif body.get("mode") == "contact":
            assert body["releasable_topic"]["kind"] == "verified_public_result"
            answer = {"decision": "draft", "ref": "c1", "based_on": [], "reason": "考虑分享", "topic": "s1"}
        else:
            assert body["topic_kind"] == "verified_public_result"
            answer = OUT
        text = answer if isinstance(answer, str) else json.dumps(answer, ensure_ascii=False)
        yield ModelChunk(delta=text), StreamOutcome()
        yield ModelChunk(done=True, finish_reason="stop"), StreamOutcome(text=text)


async def test_verified_public_broadcast_from_real_api_through_ordinary_web_dispatch(logged_in, monkeypatch):
    due = await _public_broadcast(logged_in, monkeypatch)
    model = _ResultRouter()
    monkeypatch.setattr(worker, "_MEMORY_ROUTER", model)
    _clock(monkeypatch, due)
    await worker.handle_scheduled_contact({})
    await worker.handle_scheduled_contact({})
    assert len(model.calls) == 2
    assert all(RECEIPT in wire and SECRET not in wire and "公车改站" not in wire for wire in model.calls)
    assert await _sent() == [("b", OUT)]
    async with session_scope() as db:
        row, = list(await db.scalars(select(ProactiveOpportunity)))
        assert row.target_window_id == "b" and json.loads(row.reason)["v"] == 4


@pytest.mark.parametrize("cut", ["preview", "missing_platform_stop", "experience_private", "activity_private"])
async def test_public_broadcast_requires_both_stop_receipts_and_dual_public_rows(logged_in, monkeypatch, cut):
    due = await _public_broadcast(logged_in, monkeypatch, cut=cut)
    model = _ResultRouter()
    monkeypatch.setattr(worker, "_MEMORY_ROUTER", model)
    _clock(monkeypatch, due)
    await worker.handle_scheduled_contact({})
    assert not model.calls and not await _sent()
    async with session_scope() as db:
        assert not list(await db.scalars(select(ProactiveOpportunity)))


async def test_verified_broadcast_receipt_lost_between_draft_and_handoff(logged_in, monkeypatch):
    from ling.kernel.scheduled_contact import collect_independent_contact_opportunities

    due = await _public_broadcast(logged_in, monkeypatch)
    model = _ResultRouter()
    monkeypatch.setattr(worker, "_MEMORY_ROUTER", model)
    _clock(monkeypatch, due)
    async with session_scope() as db:
        await collect_independent_contact_opportunities(db, settings=worker.get_settings(), now=due)
    await worker.handle_proactive_draft({})
    assert len(model.calls) == 2
    async with session_scope() as db:
        stop = await db.scalar(select(Operation).where(Operation.kind == "livestream.stop"))
        stop.state = "uncertain"
    await worker.handle_proactive_dispatch({})
    assert not await _sent()
    async with session_scope() as db:
        row, = list(await db.scalars(select(ProactiveOpportunity)))
        assert row.state == "rejected" and not row.delivery_operation_id and row.draft_text is None


@pytest.mark.parametrize("selection", ["pick", "prefer_newer", "revoke", "invalid", "pass"])
async def test_live_public_source_clean_model_selects_nonrecent_recipient_and_never_fans_out(
    logged_in, monkeypatch, selection,
):
    due = await _public_broadcast(logged_in, monkeypatch, multiple=True)
    await _public_persona(logged_in, prefer_newer=selection == "prefer_newer")
    model = _ResultRouter(result=selection)
    monkeypatch.setattr(worker, "_MEMORY_ROUTER", model)
    _clock(monkeypatch, due)
    await asyncio.gather(worker.handle_scheduled_contact({}), worker.handle_scheduled_contact({}))
    await worker.handle_scheduled_contact({})
    assert len(model.choices) == 1
    assert all(
        all(secret not in wire for secret in (SECRET, "公车改站", "另一人的私聊正文"))
        for wire in model.calls
    )
    async with session_scope() as db:
        ledger, = list(await db.scalars(select(IdempotencyKey).where(
            IdempotencyKey.scope == "public-result-contact-choice",
        )))
        assert ledger.result_ref == {
            "pick": "selected", "prefer_newer": "selected", "revoke": "source_or_recipient_changed",
            "invalid": "model_unavailable_or_invalid", "pass": "pass",
        }[selection]
        candidates = list(await db.scalars(select(ProactiveOpportunity)))
    if selection in {"pick", "prefer_newer"}:
        row, = candidates
        target = "b" if selection == "pick" else "original-newest"
        assert row.target_window_id == target and len(model.calls) == 3
        assert await _sent() == [(target, OUT)]
    else:
        assert not candidates and not await _sent() and len(model.calls) == 1


async def test_public_contact_can_distinguish_recipients_with_the_same_name_prefix(logged_in, monkeypatch):
    due = await _public_broadcast(logged_in, monkeypatch, multiple=True)
    await _public_persona(logged_in)
    prefix = "青桐街青年社区联合展览项目第二期公共文化工作坊联络人"
    assert len(prefix) > 24
    async with session_scope() as db:
        (await db.get_one(Subject, "friend")).display_name = prefix + "小雨"
        (await db.get_one(Subject, "friend_newest")).display_name = prefix + "小雪"

    class PickByName(_ResultRouter):
        async def stream(self, config, *, messages, **kwargs):
            body = contact_material(messages) or json.loads(messages[-1].content)
            if body.get("mode") != "public_contact_choose":
                async for item in super().stream(config, messages=messages, **kwargs):
                    yield item
                return
            self.choices.append(body)
            labels = {card["称呼"]: alias for alias, card in body["recipients"].items()}
            if prefix + "小雨" in labels:
                text = json.dumps({"decision": "draft", "recipient": labels[prefix + "小雨"]})
            else:
                text = json.dumps({"decision": "pass"})
            yield ModelChunk(delta=text), StreamOutcome()
            yield ModelChunk(done=True, finish_reason="stop"), StreamOutcome(text=text)

    router = PickByName()
    monkeypatch.setattr(worker, "_MEMORY_ROUTER", router)
    _clock(monkeypatch, due)
    await worker.handle_scheduled_contact({})
    body, = router.choices
    assert {v["称呼"] for v in body["recipients"].values()} == {prefix + "小雨", prefix + "小雪"}
    assert "另一人的私聊正文" not in str(body) and "公车改站" not in str(body)
    assert await _sent() == [("b", OUT)]
    assert prefix + "小雨" in str(router.calls) and prefix + "小雪" not in str(router.calls)


async def test_live_chooser_keeps_its_own_model_deadline_when_sweeps_overlap(logged_in, monkeypatch):
    from dataclasses import replace

    from ling.kernel.scheduled_contact import (
        PUBLIC_CHOICE_SCOPE,
        collect_independent_contact_opportunities,
    )
    from ling.ports.config import ProfileBinding
    from tests.integration.test_life_schedule_worker import _StubConfig, _usable_config

    moment = await _public_broadcast(logged_in, monkeypatch, multiple=True)
    await _public_persona(logged_in)
    _clock(monkeypatch, moment)

    def configured(timeout, revision):
        base = _usable_config()
        provider = replace(base.providers["fake-main"], provider_id="chooser",
                           timeout_seconds=timeout, request_mode="custom")
        profile = ProfileBinding(profile="dialogue.fast", provider_id="chooser", model_id="plan-lite")
        return replace(base, revision=revision, providers={**base.providers, "chooser": provider},
                       profiles={**base.profiles, "dialogue.fast": profile})

    active = configured(300, 1)
    monkeypatch.setattr(worker, "_config_reader", lambda _session: _StubConfig(active))
    entered, release = asyncio.Event(), asyncio.Event()

    class Delayed(_ResultRouter):
        async def stream(self, config, *, messages, **kwargs):
            if not self.choices:
                assert config.model_timeout("dialogue.fast") == 300
                entered.set()
                await release.wait()
            async for item in super().stream(config, messages=messages, **kwargs):
                yield item

    router = Delayed()
    monkeypatch.setattr(worker, "_MEMORY_ROUTER", router)
    running = asyncio.create_task(worker.handle_scheduled_contact({}))
    try:
        await asyncio.wait_for(entered.wait(), timeout=12)
        # A shorter policy published during the request cannot shorten a lease already taken.
        active = configured(60, 2)
        assert active.model_timeout("dialogue.fast") == 60
        async with session_scope() as db:
            assert not await collect_independent_contact_opportunities(
                db, settings=worker.get_settings(), now=moment + timedelta(seconds=180),
            )
    finally:
        release.set()
        await running
    assert len(router.choices) == 1
    async with session_scope() as db:
        ledger = (await db.scalars(select(IdempotencyKey).where(IdempotencyKey.scope == PUBLIC_CHOICE_SCOPE))).one()
        assert ledger.result_ref == "selected"
        assert len(list(await db.scalars(select(ProactiveOpportunity)))) == 1


async def test_interrupted_chooser_never_claims_again_or_becomes_a_role_pass(logged_in, monkeypatch):
    moment = await _public_broadcast(logged_in, monkeypatch, multiple=True)
    entered = asyncio.Event()
    calls = []

    class InterruptedRouter:
        async def stream(self, _config, *, messages, **_kwargs):
            calls.append(json.loads(messages[-1].content)["mode"])
            entered.set()
            await asyncio.Event().wait()
            if False:
                yield None

    monkeypatch.setattr(worker, "_MEMORY_ROUTER", InterruptedRouter())
    _clock(monkeypatch, moment)
    running = asyncio.create_task(worker.handle_scheduled_contact({}))
    await asyncio.wait_for(entered.wait(), timeout=4)
    running.cancel()
    with pytest.raises(asyncio.CancelledError):
        await running
    _clock(monkeypatch, moment + timedelta(minutes=3))
    await worker.handle_scheduled_contact({})
    async with session_scope() as db:
        ledger, = list(await db.scalars(select(IdempotencyKey).where(
            IdempotencyKey.scope == "public-result-contact-choice",
        )))
        assert ledger.result_ref == "interrupted"
        assert not list(await db.scalars(select(ProactiveOpportunity)))
    assert calls == ["public_contact_choose"] and not await _sent()



async def test_due_original_short_window_finishes_before_public_recipient_selection(logged_in, monkeypatch):
    from ling.api.routes import agenda_original_expression as original_routes

    due = await _public_broadcast(logged_in, monkeypatch, multiple=True)
    due = due.replace(second=0, microsecond=0) + timedelta(minutes=1)
    monkeypatch.setattr(original_routes, "utcnow", lambda: due - timedelta(minutes=1))
    approved = await logged_in.client.post(ROUTE, json={
        "subject_id": "friend", "window_id": "b", "original_text": IDEA,
        "confirm": "independent_original_for_this_private_window",
        "starts_at": due.isoformat(), "expires_at": (due + timedelta(minutes=1)).isoformat(),
    })
    assert approved.status_code == 201, approved.text
    decisions = []

    class OrderingRouter:
        async def stream(self, _config, *, messages, **_kwargs):
            context = contact_material(messages) or json.loads(messages[-1].content)
            if context.get("mode") == "public_contact_choose":
                assert await _sent() == [("b", ORIGINAL_WORDING)]
                decisions.append("public-choice")
                answer = {"decision": "pass"}
            elif context.get("mode") == "contact":
                assert context["releasable_topic"]["text"] == IDEA
                decisions.append("original-choice")
                answer = {"decision": "draft", "ref": "c1", "based_on": [], "reason": "准备写", "topic": "s1"}
            else:
                assert context["topic_kind"] == "new_original_expression"
                decisions.append("original-draft")
                answer = ORIGINAL_WORDING
            text = answer if isinstance(answer, str) else json.dumps(answer, ensure_ascii=False)
            yield ModelChunk(delta=text), StreamOutcome()
            yield ModelChunk(done=True, finish_reason="stop"), StreamOutcome(text=text)

    monkeypatch.setattr(worker, "_MEMORY_ROUTER", OrderingRouter())
    _clock(monkeypatch, due)
    await worker.handle_scheduled_contact({})
    assert decisions == ["original-choice", "original-draft", "public-choice"]
    assert await _sent() == [("b", ORIGINAL_WORDING)]


async def test_contact_persona_at_selection_decision_and_wording(logged_in, monkeypatch):
    from tests.integration.test_persona_profiles import _activate, _draft, _publish, _save

    due = await _public_broadcast(logged_in, monkeypatch, multiple=True)
    client = logged_in.client
    path, draft = await _draft(client, display_name="公开创作者")
    condition = "我很高兴和老朋友谈谈这次的收获。" * 24 + "不过如果她正在赶工，我会等一等。"
    example = "小纸船又靠岸了。"
    private = "我愿意在熟人的私聊里提到这次灵感。"
    draft = await _save(client, path, draft, [
        {"id": "shared", "text": PUBLIC_OLDER, "section": "relationships"},
        {"id": "example", "text": example, "section": "expression", "kind": "example"},
        {"id": "long", "text": condition, "section": "relationships"},
        {"id": "private", "text": private, "audience": "private"},
        {"id": "owner", "text": PERSONA_SECRET, "audience": "owner"},
    ])
    await _activate(client, await _publish(client, path, draft))
    model = _ResultRouter()
    monkeypatch.setattr(worker, "_MEMORY_ROUTER", model)
    _clock(monkeypatch, due)
    await worker.handle_scheduled_contact({})
    selection, decision, wording = model.calls
    assert all(condition in call and PERSONA_SECRET not in call for call in model.calls)
    assert example not in selection and example not in decision and example in wording
    assert private not in selection and private in decision and private in wording
    assert await _sent() == [("b", OUT)]


@pytest.mark.parametrize("step", ["queued", "choosing"])
async def test_persona_change_during_recipient_selection(logged_in, monkeypatch, step):
    due = await _public_broadcast(logged_in, monkeypatch, multiple=True)
    await _public_persona(logged_in)

    class Switching(_ResultRouter):
        async def stream(self, *args, **kwargs):
            if not self.calls:
                await _public_persona(logged_in, prefer_newer=True)
                if step == "queued" and kwargs.get("recheck_authorization"):
                    await kwargs["recheck_authorization"]()
            async for item in super().stream(*args, **kwargs):
                yield item

    model = Switching()
    monkeypatch.setattr(worker, "_MEMORY_ROUTER", model)
    _clock(monkeypatch, due)
    await worker.handle_scheduled_contact({})
    assert not await _sent()
    assert len(model.calls) == int(step == "choosing")
    current = _ResultRouter(result="prefer_newer")
    monkeypatch.setattr(worker, "_MEMORY_ROUTER", current)
    await asyncio.gather(worker.handle_scheduled_contact({}), worker.handle_scheduled_contact({}))
    await worker.handle_scheduled_contact({})
    assert len(current.choices) == 1
    assert await _sent() == [("original-newest", OUT)]


async def test_public_selection_never_sends_withdrawn_candidates_or_switches_to_a_default(logged_in, monkeypatch):
    due = await _public_broadcast(logged_in, monkeypatch, multiple=True)
    await _public_persona(logged_in)
    withdrew = []

    class Queued(_ResultRouter):
        async def stream(self, *args, **kwargs):
            async with session_scope() as db:
                await ConsentService(db).revoke(subject_id="friend", scope="proactive_contact")
            withdrew.append(True)
            await kwargs["recheck_authorization"]()
            async for item in super().stream(*args, **kwargs):
                yield item

    model = Queued()
    monkeypatch.setattr(worker, "_MEMORY_ROUTER", model)
    _clock(monkeypatch, due)
    await worker.handle_scheduled_contact({})
    await worker.handle_scheduled_contact({})
    assert withdrew == [True] and not model.calls and not await _sent()
    async with session_scope() as db:
        assert not list(await db.scalars(select(ProactiveOpportunity)))
