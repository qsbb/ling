"""Reverse only the derived grouping when a compacted source changes."""

from sqlalchemy import ColumnElement, func, select, tuple_, update
from sqlalchemy.ext.asyncio import AsyncSession

from ling.infra.models import MemoryRow, utcnow

COMPACTION_PREFIX = "compacted into "


async def restore_members(
    session: AsyncSession, summaries: list[MemoryRow], *eligible: ColumnElement[bool],
) -> None:
    """Undo only intact archive links. Keep each member's own scope and lifetime."""
    if not summaries:
        return
    await session.execute(update(MemoryRow).where(
        tuple_(MemoryRow.subject_id, MemoryRow.superseded_by).in_(
            [(summary.subject_id, summary.id) for summary in summaries]
        ),
        MemoryRow.archived_at.is_not(None),
        MemoryRow.archive_reason == func.concat(COMPACTION_PREFIX, MemoryRow.superseded_by),
        MemoryRow.retracted.is_(False),
        *eligible,
    ).values(archived_at=None, archive_reason=None, superseded_by=None))


async def dissolve_compactions(
    session: AsyncSession, *, subject_id: str, changed: list[str],
) -> list[str]:
    """Retire stale summaries and return their independent members to normal recall.

    The link alone can also mean correction or conflict resolution. Match the
    original compaction marker as well. An explicitly withdrawn or replaced
    summary must never reactivate the group.
    """
    if not changed:
        return []
    compacted = (
        MemoryRow.subject_id == subject_id,
        MemoryRow.archived_at.is_not(None),
        MemoryRow.archive_reason.startswith(COMPACTION_PREFIX),
    )
    # Editing an archived member replaces superseded_by with the correction.
    # Its archive marker still identifies the derived row for a later erasure.
    links = select(func.substr(MemoryRow.archive_reason, len(COMPACTION_PREFIX) + 1)).where(
        *compacted, MemoryRow.id.in_(changed),
    )
    summaries = list(await session.scalars(select(MemoryRow).where(
        MemoryRow.subject_id == subject_id, MemoryRow.id.in_(links),
    ).with_for_update().execution_options(populate_existing=True)))
    active = []
    for summary in summaries:
        if not summary.retracted and summary.archived_at is None:
            active.append(summary)
            summary.retracted = True
            summary.retracted_at = utcnow()
            summary.retract_reason = "压缩依据已变更"
    await restore_members(session, active, MemoryRow.id.not_in(changed))
    return [summary.id for summary in summaries]
