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
        self.calls.append([m.content for m in kwargs["messages"]])
        yield SimpleNamespace(delta="还想聊青桐街那件事吗？"), SimpleNamespace(error=None)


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
                    "respond": True,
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

    monkeypatch.setattr(live, "stream", think)
    transport, wid = await _base(env, monkeypatch)
    monkeypatch.setattr(live, "stream", original)
    m = await _row(FACT)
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
    m = await _row(FACT)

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
