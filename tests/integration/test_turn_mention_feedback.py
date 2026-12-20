"""A reaction can update the preceding confirmed mention, without losing self statements."""

from __future__ import annotations

import pytest
from sqlalchemy import select

from ling.infra.db import session_scope
from ling.infra.models import ActorEvent
from ling.kernel.context import ContextCompiler
from ling.models.fake import FakeProvider
from ling.ports.model import ModelChunk
from tests.integration.conftest import read_sse
from tests.integration.test_embedding_backfill import _install_stub
from tests.integration.test_memory_context_recall import _memory, _window

pytestmark = pytest.mark.w0_web


@pytest.mark.parametrize("feedback", ["别提这件事了", "谢谢你告诉我"])
async def test_web_mention_feedback_survives_settlement(logged_in, monkeypatch, feedback):
    env = logged_in
    _install_stub(monkeypatch)
    window = await _window(env)
    key = "mem_harbor"
    fact = "上周参观了航海展"
    question = "这周末我想再看看港口的航海展。"
    statement = "我比较喜欢喝拿铁"
    async with session_scope() as db:
        db.add(_memory(env, key, fact, value="航海展"))

    prompts = []

    async def respond(self, request):
        if request.profile.startswith("dialogue"):
            prompts.append("\n".join(m.content for m in request.messages if m.role == "system"))
        yield ModelChunk(delta=f"还记得那次航海展吗？{statement}。" if len(prompts) == 1 else "好呀。")
        yield ModelChunk(done=True, finish_reason="stop")

    monkeypatch.setattr(FakeProvider, "stream", respond)

    async def send(token, content):
        events = await read_sse(await env.client.post(
            f"/v1/sessions/{window}/turns", json={"client_turn_id": token, "text": content},
        ))
        assert events[-1][0] == "turn.completed"
        return events[0][1]["turn_id"]

    async def preview():
        other = await _window(env)
        async with session_scope() as db:
            view = await ContextCompiler(db, data_dir=env.settings.data_dir).compile(
                subject_id=env.subject_id, window_id=other, user_text=question,
            )
            return view.memory_ids, "\n".join(m.content for m in view.messages if m.role == "system")

    turn = await send("first", question)
    assert fact in prompts[0]
    async with session_scope() as db:
        event = (await db.scalars(select(ActorEvent).where(
            ActorEvent.type == "turn.completed", ActorEvent.causation_id == turn,
        ))).one()
        assert event.payload["recalled_keys"] == [key]
    before, previous = await preview()
    assert key in before and fact in previous and statement in previous
    await send("reaction", feedback)
    after, current = await preview()
    assert statement in current
    assert (key in after, fact in current) == (feedback == "谢谢你告诉我",) * 2
