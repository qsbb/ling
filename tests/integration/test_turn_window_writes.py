"""PostgreSQL row-lock compatibility while two turns append to the same window."""

import asyncio

import pytest
from sqlalchemy import select, text, update
from sqlalchemy.exc import DBAPIError

from ling.contracts.v1 import TurnState
from ling.domains.conversation.service import ConversationService, ReplyReceiptTarget
from ling.infra.db import get_session_factory, session_scope
from ling.infra.models import Message, Subject, Window
from ling.kernel.turn_settlement import TurnSettlement

pytestmark = pytest.mark.w0_web


async def _streaming(subject_id):
    async with session_scope() as db:
        conversation = ConversationService(db)
        window = await conversation.create_window(subject_id=subject_id, channel="onebot")
        turn = await conversation.create_turn(window.id, client_turn_id="first", config_revision=1)
        turn.state = TurnState.streaming.value
        generation = await db.scalar(select(Subject.forget_generation).where(Subject.id == subject_id))
        target = ReplyReceiptTarget(window.id, turn.id, 1, None)
        settlement = TurnSettlement(target, asyncio.Queue())
        settlement.remember_input(window, subject_id, generation)
    return settlement


async def test_concurrent_append_does_not_deadlock_settlement_or_lose_a_message(logged_in):
    settlement = await _streaming(logged_in.subject_id)
    wid = settlement.target.window_id
    factory = get_session_factory()
    async with factory() as first, factory() as second:
        a, b = ConversationService(first), ConversationService(second)
        pid = await second.scalar(text("SELECT pg_backend_pid()"))
        # A concurrent inbound already references the window. Its foreign key
        # holds KEY SHARE until commit, and its identity map predates reply A.
        cached = await second.get(Window, wid)
        other = await b.create_turn(wid, client_turn_id="second", config_revision=1)
        await a.add_message(wid, role="actor", text="第一条", turn_id=settlement.target.turn_id)
        assert cached.message_count == 0
        append = asyncio.create_task(b.add_message(wid, role="actor", text="第二条", turn_id=other.id))
        try:
            async with asyncio.timeout(10):
                while not await first.scalar(
                    text("SELECT pg_backend_pid() = ANY(pg_blocking_pids(:pid))"), {"pid": pid},
                ):
                    if append.done():
                        await append
                        pytest.fail("Second append bypassed the pending writer")
                    await asyncio.sleep(0.01)
                await settlement.check_attempt(first, lock=True)
                await first.commit()
                await append
                await second.commit()
        finally:
            if not append.done():
                append.cancel()
            await asyncio.gather(append, return_exceptions=True)

    async with session_scope() as reader:
        rows = await reader.execute(
            select(Message.sequence, Message.text).where(Message.window_id == wid).order_by(Message.sequence)
        )
        assert rows.all() == [(1, "第一条"), (2, "第二条")]
        assert (await reader.get(Window, wid)).message_count == 2


@pytest.mark.parametrize("lock", [False, True])
async def test_settlement_excludes_window_changes_only_when_locked(logged_in, lock):
    settlement = await _streaming(logged_in.subject_id)
    wid = settlement.target.window_id
    factory = get_session_factory()
    async with factory() as checker, factory() as editor:
        await settlement.check_attempt(checker, lock=lock)
        await editor.execute(text("SET LOCAL lock_timeout = '250ms'"))
        change = update(Window).where(Window.id == wid).values(archived=True)
        if lock:
            with pytest.raises(DBAPIError) as caught:
                await editor.execute(change)
            assert caught.value.orig.sqlstate == "55P03"
            await editor.rollback()
            await checker.commit()
        await editor.execute(change)
        await editor.commit()
    async with session_scope() as reader:
        assert (await reader.get(Window, wid)).archived
