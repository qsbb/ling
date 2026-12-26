"""生活时间轴与手机节奏共用的时段受众判定，调用方提供同一时间窗内的父子段。"""

from __future__ import annotations

from collections.abc import Sequence
from datetime import datetime, timedelta

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from ling.domains.agenda.calendar import calendar_source_refs
from ling.domains.agenda.timeline import (
    COMMITMENT_PROTECTIVE_MINUTES,
    REASON_ROUTINE_CONFLICT,
    REASON_TAG_PREFIX,
)
from ling.domains.goals.service import readable_commitment, reserved_commitment
from ling.infra.models import CommitmentRow, ScheduleSegmentRow


def visible_to(visibility: str | None, *, is_owner: bool) -> bool:
    """成员只读公开段，兼容没有可见性标记的旧段。"""
    return is_owner or visibility in (None, "", "public")


def _descendants(rows: Sequence[ScheduleSegmentRow], excluded: set[str]) -> set[str]:
    """细化子段仅记录父段引用，沿 block → hour → minute 继承受众。"""
    for _ in range(2):
        excluded.update(row.id for row in rows if row.parent_id in excluded)
    return excluded


def private_calendar_ids(rows: Sequence[ScheduleSegmentRow]) -> set[str]:
    known = {row.id for row in rows}
    # 正常子段一定在父段范围内。父段缺失时无法证明该时段可公开。
    return _descendants(rows, {
        row.id for row in rows
        if calendar_source_refs(row.source_event_ids) or (row.parent_id and row.parent_id not in known)
    })


async def excluded_commitments(
    session: AsyncSession, rows: Sequence[ScheduleSegmentRow], *, actor_id: str, subject_id: str | None,
) -> set[str]:
    """约定可能来自另一人的私聊。按源承诺复核，包括撤回、遗忘和取消。"""
    sources = {
        row.id: {
            ref.removeprefix("commitment:") for ref in row.source_event_ids or ()
            if isinstance(ref, str) and ref.startswith("commitment:")
        }
        for row in rows
    }
    # Old baseline rows only recorded the conflict, not the sources of the
    # two edges. Recover those edges from the matching plan when possible.
    excluded: set[str] = set()
    wake_times: dict[datetime, list[str]] = {}
    for row in rows:
        if (
            row.anchor_kind != "sleep" or sources[row.id]
            or f"{REASON_TAG_PREFIX}{REASON_ROUTINE_CONFLICT}" not in (row.source_event_ids or ())
        ):
            continue
        if row.source == "model" and calendar_source_refs(row.source_event_ids):
            # A single model night belongs to yesterday. A reservation can
            # shorten it before tomorrow even has a plan or booking segment.
            if subject_id:
                wake_times.setdefault(row.end_at, []).append(row.id)
            else:
                excluded.add(row.id)
            continue
        adjacent = [
            other for other in rows if other.plan_id == row.plan_id and other.status == row.status
            and other.anchor_kind == "commitment"
            and (row.start_at == other.end_at or row.end_at == other.start_at)
        ]
        if not adjacent and not calendar_source_refs(row.source_event_ids):
            excluded.add(row.id)
        for other in adjacent:
            sources[row.id].update(sources[other.id])
    if wake_times:
        for key, due in await session.execute(select(CommitmentRow.id, CommitmentRow.due_at).where(
            CommitmentRow.actor_id == actor_id, CommitmentRow.due_at.in_(wake_times.keys()), reserved_commitment(),
        )):
            for segment_id in wake_times[due]:
                sources[segment_id].add(key)
    ids = {ref for refs in sources.values() for ref in refs}
    if not ids:
        return _descendants(rows, excluded) if excluded else set()
    if not subject_id:
        return _descendants(rows, excluded | {key for key, refs in sources.items() if refs})
    readable = list(await session.scalars(select(CommitmentRow).where(
        CommitmentRow.actor_id == actor_id,
        CommitmentRow.subject_id == subject_id,
        CommitmentRow.id.in_(ids),
        reserved_commitment(),
        readable_commitment(),
    ).execution_options(populate_existing=True)))
    visible = {c.id: c for c in readable}
    for row in rows:
        for ref in sources[row.id]:
            current = visible.get(ref)
            if current is None:
                excluded.add(row.id)
                break
            end = current.reserved_until or current.due_at + timedelta(minutes=COMMITMENT_PROTECTIVE_MINUTES)
            # Sleep sits next to the booking. It must not inherit visibility
            # after an edit moves that booking away from the original edge.
            if row.anchor_kind == "sleep":
                matches = current.due_at == row.end_at or end == row.start_at
            else:
                matches = current.due_at <= row.start_at and row.end_at <= end
            if not matches:
                excluded.add(row.id)
                break
    return _descendants(rows, excluded)


def private_segment_ids(rows: Sequence[ScheduleSegmentRow]) -> set[str]:
    return _descendants(rows, {row.id for row in rows if row.visibility == "actor_private"})


async def visible_segments(
    session: AsyncSession,
    actor_id: str,
    segments: Sequence[ScheduleSegmentRow],
    *,
    subject_id: str | None = None,
    is_owner: bool = False,
) -> tuple[ScheduleSegmentRow, ...]:
    """没有明确受众的调度读取不能使用个人承诺或主人日历。"""
    rows = tuple(row for row in segments if row.actor_id == actor_id)
    excluded = await excluded_commitments(session, rows, actor_id=actor_id, subject_id=subject_id)
    if not is_owner:
        excluded.update(private_calendar_ids(rows))
        excluded.update(private_segment_ids(rows))
    return tuple(row for row in rows if row.id not in excluded)
