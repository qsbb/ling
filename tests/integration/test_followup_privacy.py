import json
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace

import pytest
from sqlalchemy import select

from ling import worker
from ling.domains.consent.service import ConsentService
from ling.infra.db import session_scope
from ling.infra.models import (
    IntentRow,
    MemoryRow,
    Message,
    ProactiveOpportunity,
)
from ling.models.router import StreamOutcome
from ling.ports.model import ModelChunk
from tests.integration.test_independent_activity import FACT, _base
from tests.integration.test_independent_onebot import _consent, _qq, _row
from tests.integration.test_reply_failure_diagnosis import _is_choice_call


class Router:
    def __init__(self):
        self.calls = []

    async def stream(self, *args, **kwargs):
        messages = kwargs["messages"]
        self.calls.append([m.content for m in messages])
        if [m.role for m in messages] == ["system", "user"]:
            assert kwargs["profile"] == "dialogue.fast" and not kwargs["tools"] and not kwargs["allow_fallback"]
            answer = "draft"
        else:
            assert any("此刻自己的意愿" in m.content for m in messages if m.role == "system")
            answer = "还想聊青桐街那件事吗？"
        yield ModelChunk(delta=answer), StreamOutcome()
        yield ModelChunk(done=True, finish_reason="stop"), StreamOutcome(text=answer)


@pytest.mark.parametrize(
    "change",
    [
        "none",
        "pause",
        "revoke",
        "regrant",
        "forget",
        "forget_before_draft",
        "revoke_before_draft",
        "forget_after_sent",
        "silent_revoke",
        "silent_send",
    ],
)
async def test_contact(logged_in, monkeypatch, change):
    env = logged_in
    live = env.app.state.router
    original = live.stream

    async def think(config, *, profile, messages, **kw):
        if _is_choice_call(messages):
            output = json.dumps(
                {
                    "respond": not change.startswith("silent"),
                    "reason": "想接话",
                    "length": "normal",
                    "followup": {"after_minutes": 2, "goal": "想和对方再聊聊青桐街"},
                },
                ensure_ascii=False,
            )
            yield ModelChunk(delta=output), StreamOutcome()
            yield ModelChunk(done=True), StreamOutcome(text=output)
        else:
            async for event in original(config, profile=profile, messages=messages, **kw):
                yield event

    if change.startswith("silent"):
        transport, wid = await _base(env, monkeypatch)
        before = len(transport.sent)
        monkeypatch.setattr(live, "stream", think)
        text = "青桐街的梧桐又开花了。"
        response = await _qq(env, 689751, text)
        assert response["decision"] == "silence" and len(transport.sent) == before
        m = await _row(text)
    else:
        monkeypatch.setattr(live, "stream", think)
        transport, wid = await _base(env, monkeypatch)
        m = await _row(FACT)
    monkeypatch.setattr(live, "stream", original)
    async with session_scope() as s:
        i = await s.scalar(
            select(IntentRow).where(
                IntentRow.source_ref == f"msg:{m.id}", IntentRow.kind == "reach_out"
            )
        )
        assert i is not None and i.window_id == wid
        iid = i.id
        i.not_before = datetime.now(UTC) - timedelta(seconds=1)
    await worker.handle_intent_tick({})
    async with session_scope() as s:
        oid = (await s.get(IntentRow, iid)).handoff_ref.removeprefix("opportunity:")
    if change.startswith("silent"):
        change = "revoke" if change == "silent_revoke" else "none"

    async def forget():
        async with session_scope() as s:
            memory_id = await s.scalar(
                select(MemoryRow.id).where(MemoryRow.source_message_id == m.id)
            )
        assert memory_id
        r = await env.client.post(f"/v1/memory/{memory_id}/forget")
        assert r.status_code == 200 and r.json()["forgotten"]

    if change == "forget_before_draft":
        await forget()
    if change == "revoke_before_draft":
        await _consent(env, "proactive_contact", granted=False)
    router = Router()
    monkeypatch.setattr(worker, "_MEMORY_ROUTER", router)
    await worker.handle_proactive_draft({})
    async with session_scope() as s:
        draft = (await s.get(ProactiveOpportunity, oid)).draft_text
    if change in ("revoke", "regrant"):
        await _consent(env, "proactive_contact", granted=False)
    if change == "regrant":
        await _consent(env, "proactive_contact", granted=True)
    if change == "forget":
        await forget()
    if change == "pause":
        assert (await _qq(env, 689111, "暂停主动联系")).get("delivered")
    async with session_scope() as s:
        consent = await ConsentService(s).is_active(env.subject_id, "proactive_contact")
        hidden = (await s.get(Message, m.id)).memory_hidden_at is not None
    assert consent == (change not in ("revoke", "revoke_before_draft"))
    assert hidden == (change in ("forget", "forget_before_draft"))
    n = len(transport.sent)
    await worker.handle_proactive_dispatch({})
    if change == "forget_after_sent":
        await forget()
        await worker.handle_proactive_dispatch({})
    async with session_scope() as s:
        opp = await s.get(ProactiveOpportunity, oid)
        if change in ("none", "forget_after_sent"):
            assert opp.state == "sent" and draft and draft in str(transport.sent[-1]["body"])
            assert len(transport.sent) == n + 1
        else:
            assert len(transport.sent) == n
            if change.endswith("before_draft"):
                assert not router.calls
            elif change != "pause":
                assert draft and not opp.draft_text


@pytest.mark.parametrize("change", ["none", "revoke", "forget"])
async def test_activity_followup_keeps_original_source(logged_in, monkeypatch, change):
    from ling.domains.intent.service import IntentService
    from ling.infra.models import ActivityRow

    env = logged_in
    transport, wid = await _base(env, monkeypatch)
    source = await _row(FACT)
    async with session_scope() as db:
        original = await IntentService(db, actor_id=env.settings.actor_id).propose(
            kind="act", goal="了解青桐街", source_kind="message", source_ref=f"msg:{source.id}",
            subject_id=env.subject_id, window_id=wid,
        )
    await worker.handle_intent_tick({})
    async with session_scope() as db:
        aid = await db.scalar(select(ActivityRow.id).where(ActivityRow.intent_id == original.intent_id))

    async def choose(*args, **kwargs):
        yield ModelChunk(
            delta='{"action":"reach_out","goal":"想再聊一聊青桐街"}', done=True, finish_reason="stop",
        ), StreamOutcome()

    monkeypatch.setattr(worker, "_MEMORY_ROUTER", SimpleNamespace(stream=choose))
    await worker.handle_activity_intent_step({"activity_id": aid, "step": 0})
    await worker.handle_intent_tick({})
    async with session_scope() as db:
        activity = await db.get_one(ActivityRow, aid)
        activity.checkpoint = {**activity.checkpoint, "internal_note": "自己的临时工作记录"}
    router = Router()
    monkeypatch.setattr(worker, "_MEMORY_ROUTER", router)
    await worker.handle_proactive_draft({})
    thought = "\n".join(router.calls[0])
    assert all(value in thought for value in (FACT, original.goal, "paused", "想再聊一聊青桐街"))
    assert "自己的临时工作记录" not in str(router.calls)
    async with session_scope() as db:
        followup = await db.scalar(select(IntentRow).where(IntentRow.source_ref == f"activity:{aid}"))
        assert followup and followup.state == "handed_off"
        oid = followup.handoff_ref.removeprefix("opportunity:")
        assert (await db.get(ProactiveOpportunity, oid)).draft_text
        memory_id = await db.scalar(select(MemoryRow.id).where(MemoryRow.source_message_id == source.id))
    if change == "revoke":
        await _consent(env, "proactive_contact", granted=False)
    elif change == "forget":
        assert (await env.client.post(f"/v1/memory/{memory_id}/forget")).json()["forgotten"]
        async with session_scope() as db:
            assert not (await db.get(ProactiveOpportunity, oid)).draft_text
    before = len(transport.sent)
    await worker.handle_proactive_dispatch({})
    assert len(transport.sent) - before == int(change == "none")
