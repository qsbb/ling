"""在独立事务中并发记录互动和更新情绪，验证事件归因、投影与重试幂等。"""

from __future__ import annotations

import asyncio
from datetime import UTC, datetime, timedelta
from itertools import count

import pytest
from sqlalchemy import select

from ling.contracts.v1 import Origin
from ling.domains.affect.service import AffectService
from ling.domains.relationship import service as relationship
from ling.domains.relationship.service import RelationshipService
from ling.infra.db import session_scope
from ling.infra.models import RelationshipEvent, RelationshipState
from tests.integration.conftest import TestEnv

pytestmark = pytest.mark.w0_web


async def _projection(subject_id: str):
    # 用新事务读取完整行，重试时连修改时间都应保持一致。
    stmt = select(RelationshipState.__table__).where(
        RelationshipState.actor_id == "actor_ling",
        RelationshipState.subject_id == subject_id,
    )
    async with session_scope() as session:
        return (await session.execute(stmt)).one()


@pytest.mark.parametrize("legacy_scores", [None, (0.8, -0.25)])
async def test_concurrent_warmth_events_accumulate(
    logged_in: TestEnv, monkeypatch: pytest.MonkeyPatch, legacy_scores: tuple[float, float] | None
) -> None:
    """并发的各轮都留下独立事件并更新同一投影的时间，保留历史分数。"""
    subject_id = logged_in.subject_id
    rounds = 6
    if legacy_scores is not None:
        async with session_scope() as session:
            state = await RelationshipService(session).state(subject_id)
            state.familiarity, state.trust = legacy_scores

    # 每次取时都可区分，避免依赖系统时钟精度和任务调度顺序。
    start = datetime(2026, 1, 1, tzinfo=UTC)
    ticks = count()
    monkeypatch.setattr(relationship, "utcnow", lambda: start + timedelta(seconds=next(ticks)))
    ready = asyncio.Barrier(rounds)

    async def one_round(i: int) -> datetime:
        async with session_scope() as session:
            await session.connection()
            await asyncio.wait_for(ready.wait(), timeout=10)
            service = RelationshipService(session)
            await service.record_event(
                subject_id=subject_id,
                kind="warmth",
                origin=Origin.user_statement,
                source_event_ids=[f"evt_{i}"],
                turn_id=f"turn_conc_{i}",
            )
            view = await service.current(subject_id)
            assert view is not None and view.last_interaction_at is not None
            return view.last_interaction_at

    times = await asyncio.gather(*(one_round(i) for i in range(rounds)))
    assert len(set(times)) == rounds

    row = await _projection(subject_id)
    stmt = select(RelationshipEvent).where(
        RelationshipEvent.actor_id == "actor_ling",
        RelationshipEvent.subject_id == subject_id,
    )
    async with session_scope() as session:
        events = (await session.scalars(stmt)).all()
    assert len(events) == rounds
    assert {e.turn_id: (e.kind, e.origin, e.source_event_ids) for e in events} == {
        f"turn_conc_{i}": ("warmth", "user_statement", [f"evt_{i}"]) for i in range(rounds)
    }
    assert row.last_interaction_at == max(times)
    assert (row.familiarity, row.trust) == (legacy_scores or (0.0, 0.0))


async def test_concurrent_affect_nudges_accumulate(logged_in: TestEnv) -> None:
    """N 个并发情绪注入：强度增量必须全部生效。"""
    rounds = 6

    async def one_round(i: int) -> None:
        async with session_scope() as session:
            await AffectService(session).nudge("curious", 0.05, scope="global")

    # 清掉既有状态，保证基线确定
    async with session_scope() as session:
        from ling.infra.models import AffectState

        rows = list(
            (
                await session.execute(
                    select(AffectState).where(AffectState.actor_id == "actor_ling")
                )
            ).scalars()
        )
        for row in rows:
            await session.delete(row)

    await asyncio.gather(*(one_round(i) for i in range(rounds)))

    async with session_scope() as session:
        view = await AffectService(session).current()
    expected = round(0.05 * rounds, 3)
    assert abs(view.intensity - expected) < 0.02, (
        f"情绪更新丢失：期望约 {expected}，实际 {view.intensity}"
    )


async def test_repeated_event_does_not_double_apply(logged_in: TestEnv) -> None:
    """同一轮次重试只返回已有事件，连最后互动时间也不能刷新。"""
    subject_id = logged_in.subject_id
    event_ids = []
    projections = []
    for _ in range(3):
        async with session_scope() as session:
            event = await RelationshipService(session).record_event(
                subject_id=subject_id,
                kind="warmth",
                origin=Origin.user_statement,
                source_event_ids=["evt_same"],
                turn_id="turn_same",
            )
            event_ids.append(event.id)
        projections.append(await _projection(subject_id))

    async with session_scope() as session:
        stmt = select(RelationshipEvent).where(RelationshipEvent.subject_id == subject_id)
        saved = (await session.scalars(stmt)).one()
    assert event_ids == [saved.id] * 3
    assert (saved.turn_id, saved.kind) == ("turn_same", "warmth")
    assert saved.source_event_ids == ["evt_same"]
    first = projections[0]
    assert first.last_interaction_at is not None
    assert (first.familiarity, first.trust) == (0.0, 0.0)
    assert projections == [first] * 3
