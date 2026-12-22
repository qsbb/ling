"""Reading a first encounter must not turn it into a recorded relationship."""

from __future__ import annotations

import pytest

from ling.domains.relationship.service import RelationshipService
from ling.infra.db import session_scope
from ling.infra.models import Window
from ling.kernel.autonomy import make_situation_reader
from ling.kernel.context import ContextCompiler
from tests.regression.chat_fixture import new_window

pytestmark = pytest.mark.w0_web


@pytest.mark.parametrize("reader", ["prompt", "situation"])
async def test_relationship_reads_preserve_absence_and_do_not_infer_closeness(logged_in, reader):
    subject_id = logged_in.subject_id
    window_id = await new_window(logged_in)
    async with session_scope() as session:
        actor_id = (await session.get_one(Window, window_id)).actor_id

    async def read():
        async with session_scope() as session:
            if reader == "situation":
                situation = await make_situation_reader(
                    session, actor_id=actor_id, window_id=window_id, subject_id=subject_id,
                )()
                return situation.relationship_hint
            context = await ContextCompiler(session, actor_id=actor_id).compile(
                subject_id=subject_id, window_id=window_id, user_text="说说我们聊过的事情",
            )
            return "\n".join(message.content for message in context.messages if message.role == "system")

    async def saved():
        async with session_scope() as session:
            return await RelationshipService(session, actor_id=actor_id).current(subject_id)

    assert await saved() is None
    initial = await read()
    assert "还不太熟" not in initial and "你和这个人：" not in initial
    assert await saved() is None
    async with session_scope() as session:
        writable = await RelationshipService(session, actor_id=actor_id).state(subject_id)
        writable.familiarity = 0.8
        writable.boundaries = ["请勿追问行程"]
    before = await saved()
    assert before is not None and before.familiarity == 0.8
    result = await read()
    assert "对这个人比较熟悉" not in result and "你和这个人：" not in result
    if reader == "situation":
        assert result == initial == ""
    if reader == "prompt":
        assert "请勿追问行程" in result
    else:
        assert "请勿追问行程" not in result
    assert await saved() == before
