"""What a new conversation actually sees after changing an earlier memory."""

import pytest
from sqlalchemy import select

from ling.domains.memory import graph
from ling.domains.memory.core import CoreMemoryService
from ling.infra.db import session_scope
from ling.infra.models import MemoryRow
from ling.kernel.context import ContextCompiler
from tests.integration.conftest import TestEnv
from tests.integration.test_independent_onebot import _install, _qq
from tests.integration.test_onebot_loop import FakeOneBot, _bind
from tests.integration.test_w0_web import _new_session

pytestmark = pytest.mark.w0_web


async def _context(env: TestEnv, prompt: str) -> str:
    window = await _new_session(env.client)
    async with session_scope() as db:
        compiled = await ContextCompiler(db).compile(
            subject_id=env.subject_id, window_id=window, user_text=prompt,
        )
        return "\n".join(m.content for m in compiled.messages if m.role == "system")


async def test_chat_correction_follows_an_existing_private_pin_and_event(logged_in: TestEnv) -> None:
    env = logged_in
    await _install(env, FakeOneBot())
    await _bind(env)
    async with session_scope() as db:
        db.add(MemoryRow(
            id="book", subject_id=env.subject_id, kind="assertion", text="我在改紫藤校刊",
            origin="user_statement", visibility="subject_private",
            source_event_ids=["event:book"],
        ))
        await db.flush()
        assert await CoreMemoryService(db).set_pin(env.subject_id, "book", True)
        await graph.build_memory_graph(db, subject_id=env.subject_id)
        events = await graph.read_graph(db, subject_id=env.subject_id, limit=10)
        event = events["events"][0]["id"]
    assert "紫藤校刊" in await _context(env, "早安")
    result = await _qq(env, 720001, "/更正 book 我在改白鹭月报")
    assert result.get("delivered")
    async with session_scope() as db:
        corrected = await db.scalar(select(MemoryRow).where(MemoryRow.supersedes == "book"))
        assert corrected and corrected.text == "我在改白鹭月报"
        refreshed = await graph.read_event(db, subject_id=env.subject_id, event_id=event)
        assert refreshed and refreshed["source_ids"] == [corrected.id]
    prompt = await _context(env, "早安")
    assert "白鹭月报" in prompt and "紫藤校刊" not in prompt
