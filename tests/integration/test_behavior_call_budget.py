"""Check the persisted business budget through both callers and independent transactions."""

import asyncio
from datetime import UTC, date, datetime, timedelta

import pytest
from sqlalchemy import func, select

from ling.domains.agenda import timeline
from ling.domains.media import budget
from ling.infra.db import session_scope
from ling.infra.models import BehaviorModelCallRow

pytestmark = pytest.mark.w0_web
NOW = datetime(2026, 2, 7, 17, tzinfo=UTC)
DAY = date(2026, 2, 8)
VIDEO_COST = budget.VIDEO_RESERVED_INPUT_TOKENS + budget.VIDEO_RESERVED_OUTPUT_TOKENS


async def _rows():
    async with session_scope() as db:
        return list(await db.scalars(select(BehaviorModelCallRow).order_by(BehaviorModelCallRow.id)))


async def _outline(db, key, *, attempt=None):
    return await timeline.reserve_behavior_call(
        db, actor_id="actor", plan_day=DAY, idempotency_key=key, now=NOW,
        lease_owner="scheduler", attempt=attempt,
    )


async def _video(db, key, **kwargs):
    return await budget.reserve_video_call(
        db, actor_id="actor", idempotency_key=key, now=NOW, **kwargs,
    )


async def test_legacy_reservations_and_independent_plan_days(web_env):
    """Keep expired leases charged, ignore expired rows, and use actuals only as a floor."""
    async with session_scope() as db:
        for i, (kind, state, actual) in enumerate([
            ("outline", "failed", 1), ("outline", "expired", 99000),
            ("video_watch", "committed", 6000), ("video_watch", "reserved", None),
        ]):
            db.add(BehaviorModelCallRow(
                id=f"old{i}", actor_id="actor", plan_day=DAY, kind=kind, idempotency_key=f"old{i}",
                state=state, reserved_input_tokens=2000, reserved_output_tokens=1000,
                actual_tokens=actual, lease_until=NOW - timedelta(minutes=1) if state == "reserved" else None,
            ))
    async with session_scope() as db:
        plan = await _outline(db, "same")
        assert plan and plan.attempt == 1
        next_call = await _outline(db, "next")
        assert next_call and next_call.attempt == 1
        video = await _video(db, "same", plan_day=DAY)
        assert video.ok and video.call_id
        today = await _video(db, "today")
        assert today.ok
        await timeline.finish_behavior_call(
            db, call_id=plan.call_id, state="committed", actual_tokens=2100, provider_id="planner",
        )
        await budget.finish_video_call(db, call_id=video.call_id, state="failed", error_code="timeout")
    async with session_scope() as db:
        async def totals(kind, day=DAY):
            return await timeline.day_behavior_call_totals(db, actor_id="actor", plan_day=day, kind=kind)

        assert await totals("outline") == (
            3, 3000 + 2 * (timeline.OUTLINE_RESERVED_INPUT_TOKENS + timeline.OUTLINE_RESERVED_OUTPUT_TOKENS)
        )
        assert await totals("video_watch") == (3, 9000 + VIDEO_COST)
        assert await totals("video_watch", NOW.date()) == (1, VIDEO_COST)
        assert await totals("refine") == (0, 0)
    rows = {row.id: row for row in await _rows()}
    assert set(rows) == {"old0", "old1", "old2", "old3", plan.call_id, next_call.call_id, video.call_id, today.call_id}
    assert [(rows[f"old{i}"].state, rows[f"old{i}"].actual_tokens) for i in range(4)] == [
        ("failed", 1), ("expired", 99000), ("committed", 6000), ("reserved", None),
    ]
    result = rows[plan.call_id]
    assert (result.state, result.provider_id, result.actual_tokens, result.lease_until) == (
        "committed", "planner", 2100, None,
    )
    failed = rows[video.call_id]
    assert (failed.state, failed.error_code, failed.actual_tokens, failed.lease_until) == (
        "failed", "timeout", None, None,
    )
    pending = rows[today.call_id]
    assert pending.plan_day == NOW.date() and pending.lease_owner == "media-worker"
    assert pending.lease_until == NOW + timedelta(seconds=budget.VIDEO_LEASE_SECONDS)


async def test_duplicate_attempt_and_rollback_leave_the_outer_transaction_usable(web_env):
    async with session_scope() as db:
        first = await _outline(db, "repair", attempt=1)
        assert first
        assert await _outline(db, "repair", attempt=1) is None
        assert await db.get(BehaviorModelCallRow, first.call_id)
        await db.rollback()
    assert not await _rows()
    async with session_scope() as db:
        retried = await _outline(db, "repair", attempt=1)
        assert retried
        await timeline.finish_behavior_call(
            db, call_id=retried.call_id, state="committed", actual_tokens=4100, provider_id="plan",
        )
    async with session_scope() as db:
        # Late settlement must not erase actual usage, even without a daily ceiling.
        await timeline.finish_behavior_call(db, call_id=retried.call_id, state="failed", error_code="late")
        following = await _outline(db, "over")
        assert following and following.attempt == 1
    row = next(item for item in await _rows() if item.id == retried.call_id)
    assert (row.id, row.state, row.actual_tokens, row.provider_id, row.error_code) == (
        retried.call_id, "committed", 4100, "plan", None,
    )


async def test_unlimited_planning_keeps_request_lock_and_skips_expired_attempts(web_env):
    async with session_scope() as db:
        db.add(BehaviorModelCallRow(
            id="legacy", actor_id="actor", plan_day=DAY, kind="outline", idempotency_key="repair",
            attempt=8, state="expired", reserved_input_tokens=2500, reserved_output_tokens=1000,
        ))
    async with asyncio.timeout(10), session_scope() as db:
        current = await _outline(db, "repair")
        assert current and current.attempt == 9
        async with session_scope() as other:
            assert await _outline(other, "repair") is None
            assert await _outline(other, "different")
    async with session_scope() as db:
        assert await _outline(db, "repair", attempt=9) is None
        retry = await _outline(db, "repair")
        assert retry and retry.attempt == 10


@pytest.mark.parametrize("case", ["same_attempt", "last", "room", "rollback"])
async def test_concurrent_reservations_share_only_the_daily_limit(web_env, monkeypatch, case):
    """Start the second transaction before the first commits, even on a slow runner."""
    monkeypatch.setattr(budget, "VIDEO_DAILY_TOKEN_BUDGET", VIDEO_COST * (2 if case in {"room", "same_attempt"} else 1))
    pid = asyncio.get_running_loop().create_future()

    async def competitor():
        async with session_scope() as other:
            pid.set_result(await other.scalar(select(func.pg_backend_pid())))
            return await _video(other, "first" if case == "same_attempt" else "second")

    async with asyncio.timeout(10), asyncio.TaskGroup() as tasks, session_scope() as db:
        first = await _video(db, "first")
        assert first.ok
        second = tasks.create_task(competitor())
        backend = await pid
        while not second.done() and not await db.scalar(select(func.pg_blocking_pids(backend))):
            await asyncio.sleep(0.01)
        if case == "rollback":
            await db.rollback()
    assert second.result().ok is (case in {"room", "rollback"})
    rows = await _rows()
    expected = {"first"} if case != "rollback" else set()
    if case in {"room", "rollback"}:
        expected.add("second")
    assert sorted(row.idempotency_key for row in rows) == sorted(expected)
    assert all(row.kind == "video_watch" and row.state == "reserved" for row in rows)
