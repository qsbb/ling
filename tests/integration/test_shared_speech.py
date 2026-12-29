"""A linked account can borrow a quote only while the particular grant still holds."""

from datetime import timedelta

import pytest
from sqlalchemy import select

from ling import worker
from ling.domains.consent.service import ConsentService
from ling.domains.persona.self_canon import SELF_CANON_FILENAME, SelfCanonStore
from ling.infra.db import session_scope
from ling.infra.models import ActorAccount, AwarenessItemRow, Message, utcnow
from ling.kernel.context import ContextCompiler
from ling.kernel.living_effects import TOPIC
from ling.kernel.pending_reply import projections_current
from ling.ports.config import MemoryPolicy
from tests.integration import test_onebot_loop as connector
from tests.integration.test_awareness_isolation import _set_mode
from tests.integration.test_exchange_reflection import SUBJECT, configure, exchange  # noqa: F401
from tests.integration.test_independent_onebot import _consent
from tests.integration.test_private_continuity import ROUTES, _preview
from tests.integration.test_self_account import FIRST, SECOND, _prompt, _read
from tests.regression.chat_fixture import new_window

pytestmark = pytest.mark.w0_web
SCOPE = "memory.cross_device"


async def test_same_device_can_update_a_statement_without_cross_device_permission(exchange):  # noqa: F811
    env, web, model = exchange
    await configure(env, "follow")
    fake = connector.FakeOneBot()
    connector._install(env, fake)
    await connector._bind(env)
    for index, reply in enumerate((FIRST, SECOND)):
        model.reply = reply
        request = connector._event_body(message_id=863 + index, message=SUBJECT, raw_message=SUBJECT)
        response = await connector._post(env, request)
        assert response.json()["delivered"], response.text
        async with session_scope() as db:
            observed = (await db.scalars(select(Message).filter_by(
                turn_id=response.json()["turn_id"], role="actor",
            ))).one()
            assert observed.text == reply
            if index:
                assert any(ref.startswith("past_speech:") for ref in observed.context_sources)
            window = observed.window_id
        await worker.drain_outbox(only_topic="memory.extract")
        while claim := await worker.claim_next_outbox_event(only_topic=TOPIC):
            assert await worker._run_claim(claim)
        words = [word["quote"] for word in (await _read(env, window))["entries"]]
        assert words == ([SECOND, FIRST] if index else [FIRST])
    assert len(fake.sent) == 2 and not (await _read(env, web))["entries"]


@pytest.mark.parametrize("change", ["none", "mode", "withdraw", "renew", "rebind", "direction"])
async def test_an_im_statement_needs_current_permission_on_web(exchange, change):  # noqa: F811
    env, web, model = exchange
    await configure(env, "follow")
    connector._install(env, connector.FakeOneBot())
    await connector._bind(env)
    await _set_mode(env, "continuous")
    model.reply = FIRST
    response = await connector._post(env, connector._event_body(message=SUBJECT, raw_message=SUBJECT))
    assert response.json()["delivered"]
    async with session_scope() as db:
        window = (await db.scalars(select(Message.window_id).filter_by(
            turn_id=response.json()["turn_id"], role="actor",
        ))).one()
    await worker.drain_outbox(only_topic="memory.extract")
    while claim := await worker.claim_next_outbox_event(only_topic=TOPIC):
        assert await worker._run_claim(claim)

    assert FIRST in (await _prompt(env, window))[0]
    assert not (await _read(env, web))["entries"] and FIRST not in (await _prompt(env, web))[0]
    await _consent(env, SCOPE)
    assert not (await _read(env, web))["entries"] and FIRST not in (await _prompt(env, web))[0]
    explicit = await _preview(env, window, web)
    assert (await env.client.put(ROUTES, json=explicit)).status_code == 200
    before, refs = await _prompt(env, web)
    assert FIRST in before and any(r.startswith("speech_share:") for r in refs)
    assert [word["quote"] for word in (await _read(env, web))["entries"]] == [FIRST]
    model.reply = SECOND
    response = await env.client.post(
        f"/v1/sessions/{web}/turns", json={"client_turn_id": "other-device", "text": "现在也喜欢吗？"},
    )
    assert response.status_code == 200 and "turn.completed" in response.text, response.text

    async def history():
        async with session_scope() as db:
            context = await ContextCompiler(
                db, data_dir=env.settings.data_dir, memory_policy=MemoryPolicy(max_injected_memories=0),
            ).compile(subject_id=env.subject_id, window_id=web, user_text="你刚才说了什么？")
        return [m.content for m in context.messages if m.role == "assistant"], context.context_sources

    visible, history_refs = await history()
    assert SECOND in visible
    assert SECOND in str((await _read(env, web))["entries"])
    # Only the original has its own text. The derived Web answer must be a scoped reference.
    entries = SelfCanonStore(env.settings.data_dir / SELF_CANON_FILENAME).list_active(
        env.settings.actor_id, subject_id=env.subject_id,
    )
    assert len(entries) == 2 and entries[0].reference_digest and not entries[0].statement
    assert entries[1].statement in FIRST
    if change == "direction":
        sibling = await new_window(env)
        assert not (await _read(env, sibling))["entries"]
        assert SECOND not in (await _prompt(env, sibling))[0]
        choice = await _preview(env, window, web)
        assert (await env.client.put(ROUTES, json={**choice, "enabled": False})).status_code == 200
    if change == "mode":
        await _set_mode(env, "per_window")
    if change in ("withdraw", "renew"):
        await _consent(env, SCOPE, granted=False)
        if change == "renew":
            await _consent(env, SCOPE)
    if change == "rebind":
        async with session_scope() as db:
            binding = (await db.scalars(select(ActorAccount).filter_by(subject_id=env.subject_id))).one()
            binding.consent_revision = (await ConsentService(db).get(env.subject_id, SCOPE)).revision
    async with session_scope() as db:
        for old in (refs, history_refs):
            assert await projections_current(
                db, sources=old, window_id=web, subject_id=env.subject_id,
            ) == (change == "none")
    assert (SECOND in (await history())[0]) == (change == "none")
    assert (SECOND in str((await _read(env, web))["entries"])) == (change == "none")
    assert (FIRST in (await _prompt(env, web))[0]) == (change == "none")
    assert FIRST in (await _prompt(env, window))[0]


@pytest.mark.parametrize("change", ["expired", "hidden", "revoked", "replaced"])
async def test_reply_informed_only_by_a_shared_fact_keeps_its_own_target_and_proof(exchange, change):  # noqa: F811
    env, web, model = exchange
    await configure(env, "follow")
    connector._install(env, connector.FakeOneBot())
    await connector._bind(env)
    await _set_mode(env, "continuous")
    model.reply = "听见了。"
    sent = await connector._post(env, connector._event_body(message=SUBJECT, raw_message=SUBJECT))
    assert sent.json()["delivered"]
    async with session_scope() as db:
        source = (await db.scalars(select(Message).filter_by(
            turn_id=sent.json()["turn_id"], role="user",
        ))).one()
        window, original = source.window_id, source.id
    await worker.drain_outbox(only_topic="memory.extract")
    while claim := await worker.claim_next_outbox_event(only_topic=TOPIC):
        assert await worker._run_claim(claim)
    await _consent(env, SCOPE)

    async def enable(target):
        assert (await env.client.put(ROUTES, json=await _preview(env, window, target))).is_success

    await enable(web)
    model.reply = SECOND
    answer = await env.client.post(
        f"/v1/sessions/{web}/turns", json={"client_turn_id": "fact-only", "text": "现在想喝什么？"},
    )
    assert answer.is_success and "turn.completed" in answer.text
    async with session_scope() as db:
        row = (await db.scalars(select(Message).filter_by(window_id=web, role="actor"))).one()
        refs = set(row.context_sources or ())
        assert any(ref.startswith("awareness:") for ref in refs)
        assert not any(ref.startswith(("speech_share:", "speech_origin:")) for ref in refs)

    async def inspect(target):
        async with session_scope() as db:
            compiled = await ContextCompiler(db, data_dir=env.settings.data_dir).compile(
                subject_id=env.subject_id, window_id=target, user_text="你刚才说了什么？",
            )
        history = [m.content for m in compiled.messages if m.role == "assistant"]
        return SECOND in history, SECOND in str((await _read(env, target))["entries"]), compiled.context_sources

    seen, indexed, used = await inspect(web)
    assert seen and indexed
    assert {ref for ref in refs if ref.startswith("awareness:")} <= set(used)
    ledger = SelfCanonStore(env.settings.data_dir / SELF_CANON_FILENAME).list_active(
        env.settings.actor_id, subject_id=env.subject_id,
    )
    assert len(ledger) == 1 and ledger[0].reference_digest and not ledger[0].statement
    sibling = await new_window(env)
    await enable(sibling)
    # The sibling can see the same underlying fact, never the first target's borrowed reply.
    sibling_history, sibling_index, sibling_refs = await inspect(sibling)
    assert not sibling_history and not sibling_index and any(r.startswith("awareness:") for r in sibling_refs)
    assert not (await _read(env, window))["entries"]
    assert (await inspect(web))[:2] == (True, True)
    if change == "revoked":
        choice = await _preview(env, window, web)
        assert (await env.client.put(ROUTES, json={**choice, "enabled": False})).is_success
        await enable(web)
    elif change == "hidden":
        async with session_scope() as db:
            (await db.get_one(Message, original)).memory_hidden_at = utcnow()
    else:
        async with session_scope() as db:
            cached = (await db.scalars(select(AwarenessItemRow).filter_by(
                source_window_id=window, kind="subject_fact",
            ))).one()
            assert await projections_current(db, sources=used, subject_id=env.subject_id, window_id=web)
            with db.no_autoflush:
                cached.invalidated_at = utcnow()
                assert not await projections_current(db, sources=used, subject_id=env.subject_id, window_id=web)
                assert cached.invalidated_at is not None
                cached.invalidated_at = None
            await db.flush()
            async with session_scope() as writer:
                fact = await writer.get_one(AwarenessItemRow, cached.id)
                if change == "expired":
                    fact.expires_at = utcnow() - timedelta(seconds=1)
                else:
                    fact.text = "这个人喜欢画画。"
            assert not await projections_current(db, sources=used, subject_id=env.subject_id, window_id=web)
    assert (await inspect(web))[:2] == (False, False)
    async with session_scope() as db:
        assert not await projections_current(db, sources=used, subject_id=env.subject_id, window_id=web)
