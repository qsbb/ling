"""Exercise native group admission, real Postgres snapshots and the worker against a fake QQ peer."""
from __future__ import annotations

import asyncio
from datetime import timedelta

import pytest
from sqlalchemy import select, update

from ling import worker
from ling.domains.attention.focused import FOCUSED_OBSERVE_ONLY
from ling.domains.attention.service import GroupAttentionScheduler
from ling.infra.db import session_scope
from ling.infra.models import (
    AttentionCursorRow,
    AttentionPollLogRow,
    IdempotencyKey,
    InboundDiagnostic,
    Message,
    Window,
    utcnow,
)
from ling.infra.platform_messages import ONEBOT_VIEW_SOURCE_SCOPE, PLATFORM_MESSAGE_ID_SCOPE
from ling.kernel.phone_attention import _notification
from tests.integration.test_group_participation_acceptance import MENTION, PASS, _reply
from tests.integration.test_group_participation_acceptance import room as room  # noqa: F401
from tests.integration.test_onebot_loop import GROUP, QQ_USER

pytestmark = pytest.mark.w0_web


async def _backlog(room, count):
    """Use a real receipt for the first question and the same receiver proofs for intervening input."""
    await room.configure(debug=False)
    initial = await room.offer(80101, "很早的小组讨论")
    assert initial["decision"] == "deferred_attention"
    async with session_scope() as db:
        first = (await db.scalars(select(Message).where(Message.text == "很早的小组讨论"))).one()
        key = first.window_id
        now = utcnow()
        first.created_at = now - timedelta(hours=2)
        for n in range(2, count + 1):
            local, mid = f"chat-{n}", str(80100 + n)
            db.add(Message(
                id=local, window_id=key, role="user", sequence=first.sequence + n - 1,
                sender_subject_id=first.sender_subject_id, attention_state="unseen", text=f"讨论第{n}条。",
                created_at=now - timedelta(seconds=(count - n) * 4),
            ))
            db.add_all([
                IdempotencyKey(id="origin-" + mid, scope=ONEBOT_VIEW_SOURCE_SCOPE,
                               key=local, result_ref=f"10001:{mid}::{QQ_USER}"),
                IdempotencyKey(id="platform-" + mid, scope=PLATFORM_MESSAGE_ID_SCOPE, key=local, result_ref=mid),
            ])
        scheduler = GroupAttentionScheduler(db, actor_id=room.env.settings.actor_id)
        await scheduler.ensure_cursor(key)
    return key


async def _next(key):
    async with session_scope() as db:
        cursor = await db.get(AttentionCursorRow, key)
        cursor.next_due_at = utcnow()
        cursor.last_call_at = utcnow() - timedelta(minutes=1)
    await worker.handle_attention_tick({})


@pytest.mark.parametrize("count", [17, 29, 792])
async def test_browse_latest_once_and_wait_for_real_new_message(room, count):
    key = await _backlog(room, count)
    room.answer = PASS
    await worker.handle_attention_tick({})
    assert len(room.choices) == 1 and f"讨论第{count}条。" in room.choices[0]
    assert f"讨论第{count - 8}条。" not in room.choices[0]
    async with session_scope() as db:
        entries = list((await db.scalars(select(Message).where(
            Message.window_id == key, Message.role == "user",
        ).order_by(Message.sequence))).all())
        assert len(entries) == count
        assert all(m.seen_at is None for m in entries[:-8])
        assert all(m.seen_at and m.attention_state == "seen" for m in entries[-8:])
        cursor = await db.get(AttentionCursorRow, key)
        assert cursor.focused_until > utcnow() and cursor.lease_until is None
        window = await db.get(Window, key)
        assert window.actor_read_sequence == entries[-1].sequence
    await _next(key)
    assert len(room.choices) == 1
    await room.offer(81300, "新问题，散热怎么办？")
    room.answer = _reply("可以先看看出风口。")
    await _next(key)
    assert len(room.choices) == 2 and "新问题，散热怎么办？" in room.choices[-1]
    assert room.peer.attempts == [(GROUP, "可以先看看出风口。")]


async def test_listen_from_direct_mention_does_not_go_back_over_ordinary_backlog(room):
    key = await _backlog(room, 114)
    await room.choose(81500, MENTION + "来听听新进展。", PASS)
    assert len(room.choices) == 1
    await _next(key)
    assert len(room.choices) == 1 and not room.peer.attempts
    async with session_scope() as db:
        assert (await db.get(Message, "chat-2")).seen_at is None
    await room.offer(81501, "已经找到原因啦。")
    await _next(key)
    assert len(room.choices) == 2 and "已经找到原因啦。" in room.choices[-1]


async def test_notification_reports_real_count_and_latest_age_without_old_passive_items(room):
    key = await _backlog(room, 792)
    async with session_scope() as db:
        await db.execute(update(Message).where(Message.id == "chat-791").values(
            handled_reason=FOCUSED_OBSERVE_ONLY,
        ))
        await db.execute(update(Message).where(Message.id == "chat-2").values(retracted_at=utcnow()))
        await db.execute(update(Message).where(Message.id == "chat-3").values(
            created_at=utcnow() - timedelta(hours=8),
        ))
        notice = await _notification(db, await db.get(Window, key), utcnow())
        assert notice and notice.message_ids[-1] == "chat-792"
        assert notice.latest == (await db.get(Message, "chat-792")).created_at
        assert notice.unread_count == 789
        assert len(notice.message_ids) < notice.unread_count
        await db.execute(update(Message).where(Message.window_id == key).values(
            handled_reason=FOCUSED_OBSERVE_ONLY,
        ))
        scheduler = GroupAttentionScheduler(db, actor_id=room.env.settings.actor_id)
        assert key not in await scheduler.due_windows(unread_only=True)


@pytest.mark.parametrize("count", [1, 12])
async def test_real_change_after_choice_is_rechecked_or_deferred_with_actual_cost(room, count):
    await room.configure(debug=False)
    room.release.clear()
    room.answer = lambda prompt: PASS if "临时取消" in prompt else _reply("我也去。")
    await room.offer(81800, "周六还去吗？")
    pending = asyncio.create_task(worker.handle_attention_tick({}))
    try:
        await asyncio.wait_for(room.started.wait(), 20)
        for n in range(count):
            await room.offer(81801 + n, f"临时取消第{n}项。")
    finally:
        room.release.set()
        await pending
    assert not room.peer.attempts
    async with session_scope() as db:
        original = (await db.scalars(select(Message).where(Message.text == "周六还去吗？"))).one()
        log = (await db.scalars(select(AttentionPollLogRow).where(
            AttentionPollLogRow.window_id == original.window_id,
        ))).one()
        assert log.llm_calls == len(room.choices) == (2 if count == 1 else 1)
        assert (await db.get(AttentionCursorRow, original.window_id)).lease_until is None
        if count == 1:
            assert original.attention_state == "seen" and log.decision == "ignored"
        else:
            assert original.attention_state == "unseen" and log.reason == "group_input_changed"
            assert log.decision != "browse"
            trace = (await db.scalars(select(InboundDiagnostic).where(
                InboundDiagnostic.message_id == original.id,
            ))).one()
            assert trace.phases[-1]["reason"] == "group_input_changed"
            assert trace.phases[-1]["status"] != "provider_failed"
            assert not (await db.get(Window, original.window_id)).actor_read_sequence


@pytest.mark.parametrize("confirmed", [False, True])
async def test_recover_older_versions_only_from_confirmed_reads_not_cleared_badges(room, confirmed):
    key = await _backlog(room, 40)
    async with session_scope() as db:
        window = await db.get(Window, key)
        window.actor_read_sequence = (await db.get(Message, "chat-40")).sequence
        if confirmed:
            await db.execute(update(Message).where(
                Message.window_id == key, Message.sequence > window.actor_read_sequence - 8,
            ).values(attention_state="seen", seen_at=utcnow()))
        cursor = await db.get(AttentionCursorRow, key)
        cursor.last_sequence = 0
        cursor.focused_until = utcnow() + timedelta(minutes=1)
    await _next(key)
    assert len(room.choices) == (0 if confirmed else 1)
    if not confirmed:
        assert "讨论第40条。" in room.choices[0]
    async with session_scope() as db:
        assert (await db.get(Message, "chat-2")).seen_at is None
        scheduler = GroupAttentionScheduler(db, actor_id=room.env.settings.actor_id)
        assert key not in await scheduler.due_windows(now=utcnow() + timedelta(minutes=2), unread_only=True)


async def test_ordinary_notifications_do_not_wait_behind_passive_group(room):
    key = await _backlog(room, 12)
    async with session_scope() as db:
        await db.execute(update(Message).where(Message.window_id == key).values(
            handled_reason=FOCUSED_OBSERVE_ONLY,
        ))
        cursor = await db.get(AttentionCursorRow, key)
        cursor.focused_until = utcnow() + timedelta(minutes=10)
    await room.offer(81892, "另一群正在讨论续集。", group="88900")
    await worker.handle_attention_tick({})
    assert len(room.choices) == 1 and "另一群正在讨论续集。" in room.choices[0]
    async with session_scope() as db:
        assert not await db.scalar(select(AttentionPollLogRow.id).where(AttentionPollLogRow.window_id == key))
        assert not await db.scalar(select(Message.id).where(Message.window_id == key, Message.seen_at.is_not(None)))
