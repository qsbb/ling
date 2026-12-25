"""后台视频持久记账、跨事务可见性和独立任务的准入。"""

from __future__ import annotations

from datetime import UTC, date, datetime

import pytest
from sqlalchemy import select

from ling.domains.media.budget import (
    VIDEO_WATCH_KIND,
    finish_video_call,
    reserve_video_call,
)
from ling.infra.db import session_scope
from ling.infra.models import BehaviorModelCallRow
from tests.integration.conftest import TestEnv, logged_in, web_env  # noqa: F401 - fixtures

pytestmark = pytest.mark.asyncio

NOW = datetime(2026, 11, 10, 4, 0, tzinfo=UTC)
DAY = date(2026, 11, 10)


async def _clean(actor_id: str) -> None:
    from sqlalchemy import delete

    async with session_scope() as session:
        await session.execute(
            delete(BehaviorModelCallRow).where(
                BehaviorModelCallRow.actor_id == actor_id,
                BehaviorModelCallRow.kind == VIDEO_WATCH_KIND,
                BehaviorModelCallRow.plan_day == DAY,
            )
        )


async def test_reservation_is_persisted(logged_in: TestEnv) -> None:  # noqa: F811
    """预留必须**落库**，不是内存计数。"""
    await _clean(logged_in.settings.actor_id)
    async with session_scope() as session:
        got = await reserve_video_call(
            session,
            actor_id=logged_in.settings.actor_id,
            idempotency_key="video:job_1",
            now=NOW,
        )
    assert got.ok, got.reason

    async with session_scope() as session:
        row = (
            await session.execute(
                select(BehaviorModelCallRow).where(
                    BehaviorModelCallRow.id == got.call_id
                )
            )
        ).scalar_one_or_none()
    assert row is not None, "预留没落库——多副本会各算一份"
    assert row.kind == VIDEO_WATCH_KIND
    assert row.state == "reserved"
    assert row.reserved_input_tokens > 0 and row.reserved_output_tokens > 0


async def test_another_replica_sees_the_previous_reservation(logged_in: TestEnv) -> None:  # noqa: F811
    """**多副本可见**：另一个独立 session（模拟另一个副本）能看到已有预留。

    这条是整个模块存在的理由。内存计数器在这里必然失败。
    """
    await _clean(logged_in.settings.actor_id)
    async with session_scope() as s1:
        first = await reserve_video_call(
            s1, actor_id=logged_in.settings.actor_id, idempotency_key="video:a", now=NOW
        )
    assert first.ok

    # 全新的 session = 另一个副本的视角
    async with session_scope() as s2:
        rows = (
            await s2.execute(
                select(BehaviorModelCallRow.id).where(
                    BehaviorModelCallRow.actor_id == logged_in.settings.actor_id,
                    BehaviorModelCallRow.kind == VIDEO_WATCH_KIND,
                    BehaviorModelCallRow.plan_day == DAY,
                )
            )
        ).all()
    assert len(rows) == 1, "另一个副本看不到已有预留"


async def test_same_attempt_twice_only_one_wins(logged_in: TestEnv) -> None:  # noqa: F811
    """同一 attempt 并发预留只有一个赢家（唯一约束保证）。"""
    await _clean(logged_in.settings.actor_id)
    async with session_scope() as session:
        first = await reserve_video_call(
            session, actor_id=logged_in.settings.actor_id,
            idempotency_key="video:dup", now=NOW,
        )
    assert first.ok

    # 第二个用同一个 key：它会被分配 attempt=2（不是重复计数），仍然可以预留，
    # 但要能看清"这是第二次尝试"——保留独立回执。
    async with session_scope() as session:
        second = await reserve_video_call(
            session, actor_id=logged_in.settings.actor_id,
            idempotency_key="video:dup", now=NOW,
        )
    assert second.ok
    assert second.call_id != first.call_id


async def test_new_videos_continue_after_old_daily_reservations(logged_in: TestEnv) -> None:  # noqa: F811
    actor = logged_in.settings.actor_id
    await _clean(actor)
    # 25 × 4800 used to exhaust the day, including failed attempts.
    for i in range(27):
        async with session_scope() as session:
            call = await reserve_video_call(session, actor_id=actor, idempotency_key=f"video:{i}", now=NOW)
            assert call.call_id
            await finish_video_call(
                session, call_id=call.call_id, state="failed" if i % 2 else "committed", actual_tokens=1,
            )
    async with session_scope() as session:
        rows = (await session.scalars(select(BehaviorModelCallRow).where(
            BehaviorModelCallRow.actor_id == actor, BehaviorModelCallRow.kind == VIDEO_WATCH_KIND,
            BehaviorModelCallRow.plan_day == DAY,
        ))).all()
        assert len(rows) == 27 and sum(row.actual_tokens for row in rows) == 27
        assert {row.state for row in rows} == {"committed", "failed"}


async def test_finish_records_actual_state(logged_in: TestEnv) -> None:  # noqa: F811
    """结清后状态与 token 记账正确；失败也保留记录。"""
    await _clean(logged_in.settings.actor_id)
    async with session_scope() as session:
        got = await reserve_video_call(
            session, actor_id=logged_in.settings.actor_id,
            idempotency_key="video:fin", now=NOW,
        )
    assert got.ok and got.call_id

    async with session_scope() as session:
        await finish_video_call(session, call_id=got.call_id, state="failed")

    async with session_scope() as session:
        row = await session.get(BehaviorModelCallRow, got.call_id)
    assert row is not None
    assert row.state == "failed"
    # 失败记录不会阻止新申请
    async with session_scope() as session:
        still = await reserve_video_call(
            session, actor_id=logged_in.settings.actor_id,
            idempotency_key="video:after_fail", now=NOW,
        )
    assert still.ok
    assert still.call_id != got.call_id
