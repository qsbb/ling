"""A chain of quotes must keep the original evidence even at a recall budget of one."""

import pytest
from sqlalchemy import select

from ling.infra.db import session_scope
from ling.infra.models import Message, OutboxEvent, Turn, Window, utcnow
from ling.kernel.context import ContextCompiler
from ling.kernel.pending_reply import needs_recheck, projections_current, uses_projection
from ling.models.fake import FakeProvider
from ling.ports.config import MemoryPolicy
from ling.ports.model import ModelChunk
from tests.integration.conftest import read_sse
from tests.integration.test_audience_snapshot import _window
from tests.integration.test_memory_policy import _publish
from tests.integration.test_self_account import FIRST, PLAN, WORK, _prompt, _read, _say
from tests.integration.test_speech_persona import _role, _select
from tests.integration.test_turn_draft_effects import _answer, _send
from tests.integration.test_turn_settlement import _facts

pytestmark = pytest.mark.w0_web


async def _history(env, window):
    async with session_scope() as db:
        context = await ContextCompiler(
            db, data_dir=env.settings.data_dir, memory_policy=MemoryPolicy(max_injected_memories=0),
        ).compile(subject_id=env.subject_id, window_id=window, user_text="你刚才说了什么？")
    return [m.content for m in context.messages if m.role == "assistant"], context.context_sources


@pytest.mark.parametrize("change", ["input", "sources", "cycle"])
async def test_recent_history_keeps_direct_inputs_and_follows_older_ones(logged_in, monkeypatch, change):
    env = logged_in
    await _publish(env, {"memory": {"max_injected_memories": 1}})
    room = await _window(env)
    turns = []
    for i, text in enumerate((FIRST, PLAN, WORK)):
        _answer(monkeypatch, text)
        events = await _send(env, room, f"story-{i}")
        _, incoming, (reply,), _ = await _facts(events[0][1]["turn_id"])
        assert reply.text == text
        turns.append((incoming.id, reply.id, reply.context_sources or []))
    (start, first, _), (middle, second, _), (_, last, refs) = turns
    assert {f"message:{middle}", f"message:{second}"} <= set(refs)
    assert f"message:{first}" not in refs
    assert [ref.split(":")[1] for ref in refs if ref.startswith("speech_origin:")] == [second]
    elsewhere = await _window(env)
    system, proof = await _prompt(env, elsewhere, memory_policy=MemoryPolicy(max_injected_memories=1))
    assert WORK in system
    async with session_scope() as db:
        if change == "input":
            (await db.get_one(Message, start)).memory_hidden_at = utcnow()
        elif change == "sources":
            row = await db.get_one(Message, second)
            row.context_sources = [ref for ref in row.context_sources if ref != f"message:{first}"]
        else:
            row = await db.get_one(Message, first)
            row.context_sources = [f"speech_origin:{last}:obsolete"]
    async with session_scope() as db:
        assert not await projections_current(db, sources=proof, subject_id=env.subject_id, window_id=elsewhere)
    assert WORK not in (await _prompt(env, elsewhere))[0] and WORK not in (await _history(env, room))[0]


@pytest.mark.parametrize("lost", ["input", "reply", "attempt", "receipt", "archive", "correction", "persona"])
async def test_three_private_chats_cannot_cut_the_chain_of_evidence(logged_in, monkeypatch, lost):
    env = logged_in
    await _publish(env, {"memory": {"max_injected_memories": 1}})
    first, source, original = await _say(env, monkeypatch, FIRST)
    _, _, second = await _say(env, monkeypatch, PLAN)
    third, _, last = await _say(env, monkeypatch, WORK)
    assert f"message:{original.id}" in second.context_sources
    assert f"message:{second.id}" in last.context_sources
    fourth = await _window(env)
    before, refs = await _prompt(env, fourth, memory_policy=MemoryPolicy(max_injected_memories=1))
    assert WORK in before and PLAN not in before and FIRST not in before
    assert [row["quote"] for row in (await _read(env, fourth))["entries"]] == [WORK]
    history, old = await _history(env, third)
    assert WORK in history and needs_recheck(old) and not uses_projection(old)

    if lost == "persona":
        other = await _role(env)
        await _select(env, third, other)
        await _select(env, fourth, other)
    else:
        async with session_scope() as db:
            if lost == "input":
                (await db.get_one(Message, source.id)).memory_hidden_at = utcnow()
            if lost == "reply":
                (await db.get_one(Message, original.id)).recalled_at = utcnow()
            if lost == "attempt":
                (await db.get_one(Turn, original.turn_id)).attempt += 1
            if lost == "receipt":
                receipt = (await db.scalars(select(OutboxEvent).where(
                    OutboxEvent.topic == "living.project",
                    OutboxEvent.payload["message_id"].as_string() == original.id,
                ))).one()
                receipt.state = "cancelled"
            if lost == "archive":
                (await db.get_one(Window, first)).archived = True
            if lost == "correction":
                (await db.get_one(Message, original.id)).text = "那时其实想喝白水。"

    assert not (await _read(env, fourth))["entries"]
    assert WORK not in (await _prompt(env, fourth))[0] and WORK not in (await _history(env, third))[0]
    async with session_scope() as db:
        for window, prior in ((fourth, refs), (third, old)):
            assert not await projections_current(db, sources=prior, subject_id=env.subject_id, window_id=window)


@pytest.mark.parametrize("forget", [True, False])
async def test_recent_history_validates_the_origin_even_without_new_recall(logged_in, monkeypatch, forget):
    env = logged_in
    _, source, _ = await _say(env, monkeypatch, FIRST)
    where, _, _ = await _say(env, monkeypatch, PLAN)
    await _publish(env, {"memory": {"max_injected_memories": 0}})
    seen = []

    async def stream(self, request):
        if request.profile.startswith("dialogue"):
            seen.extend(m.content for m in request.messages if m.role == "assistant")
            yield ModelChunk(delta="等下先去取画笔。")
            if forget:
                async with session_scope() as db:
                    (await db.get_one(Message, source.id)).memory_hidden_at = utcnow()
        yield ModelChunk(done=True, finish_reason="stop")

    monkeypatch.setattr(FakeProvider, "stream", stream)
    events = await read_sse(await env.client.post(
        f"/v1/sessions/{where}/turns", json={"client_turn_id": "paint", "text": "接下来呢？"},
    ))
    assert PLAN in seen
    assert ("取画笔" in str(events)) is not forget


@pytest.mark.parametrize("hidden", [False, True])
async def test_quoting_a_history_message_uses_its_own_authority(logged_in, monkeypatch, hidden):
    env = logged_in
    _, source, _ = await _say(env, monkeypatch, FIRST)
    where, _, latest = await _say(env, monkeypatch, PLAN)
    await _publish(env, {"memory": {"max_injected_memories": 0}})
    if hidden:
        async with session_scope() as db:
            (await db.get_one(Message, source.id)).memory_hidden_at = utcnow()
    prompts = []

    async def stream(self, request):
        if request.profile.startswith("dialogue"):
            prompts.extend(m.content for m in request.messages)
            yield ModelChunk(delta="好呀，今天先来试试。")
        yield ModelChunk(done=True, finish_reason="stop")

    monkeypatch.setattr(FakeProvider, "stream", stream)
    events = await read_sse(await env.client.post(
        f"/v1/sessions/{where}/turns",
        json={"client_turn_id": "quote", "text": "还记得这句吗？", "reply_to_message_id": latest.id},
    ))
    assert (PLAN in str(prompts)) is not hidden
    if not hidden:
        assert "今天先来试试" in str(events)
