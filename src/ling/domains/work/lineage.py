"""Reopen only the witnessed predecessors, with bounded reads and no durable cache."""

from dataclasses import dataclass

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from ling.infra.models import WorkEvent, WorkRow

# Keep a bounded number of old checkpoint documents and drafts in memory.
PAGE_SIZE = 16


@dataclass(frozen=True)
class Evidence:
    events: dict[int, WorkEvent]
    observed: set[int]


async def _read_page(db: AsyncSession, wid: str, start: int) -> dict[int, WorkEvent]:
    rows = await db.scalars(
        select(WorkEvent)
        .where(
            WorkEvent.work_id == wid,
            WorkEvent.seq <= start,
            WorkEvent.kind == "read",
            WorkEvent.data.has_key("previous"),
        )
        .order_by(WorkEvent.seq.desc())
        .limit(PAGE_SIZE)
        .execution_options(populate_existing=True)
    )
    return {row.seq: row for row in rows}


async def _check_page(db: AsyncSession, w: WorkRow, reads: list[WorkEvent]) -> bool:
    from .observations import observed_drafts
    from .service import _edition_current, knowledge_current

    refs = set()
    knowledge: dict[str, str] = {}
    for read in reads:
        previous = read.data["previous"]
        refs.add(previous["ref"])
        if (check := previous.get("verification")) is not None:
            if type(check) is not int or not 0 < check < read.seq:
                return False
            refs.add(check)
        for proof in previous.get("done", {}).values():
            if type(ref := proof.get("ref")) is int:
                if not 0 < ref < read.seq:
                    return False
                refs.add(ref)
        for key, value in previous.get("knowledge", {}).items():
            if knowledge.setdefault(key, value) != value:
                return False
    if not await knowledge_current(db, w, refs=knowledge):
        return False
    rows = await db.scalars(
        select(WorkEvent)
        .where(WorkEvent.work_id == w.id, WorkEvent.seq.in_(refs))
        .execution_options(populate_existing=True)
    )
    events = {row.seq: row for row in rows}
    if events.keys() != refs:
        return False
    observed = await observed_drafts(db, w, [*reads, *events.values()])
    evidence = Evidence(events, observed)
    for read in reads:
        previous = read.data["previous"]
        if (
            read.seq not in observed
            or events[previous["ref"]].data.get("digest") != read.data.get("digest")
            or not await _edition_current(db, w, cycle=previous, evidence=evidence)
        ):
            return False
    return True


async def predecessors_current(db: AsyncSession, w: WorkRow, *, cycle: dict | None) -> bool:
    """Check the exact linked reads, including those before the first page."""
    from .service import digest

    progress = cycle or w.progress
    match_checkpoint = cycle is None
    revision = cycle.get("revision") if cycle else w.revision
    if type(revision) is not int:
        return False
    upper = w.cursor + 1
    page: dict[int, WorkEvent] = {}
    reads: list[WorkEvent] = []
    while "prior_read" in progress:
        link = progress["prior_read"]
        seq = link.get("seq") if isinstance(link, dict) else None
        if type(seq) is not int or not 0 < seq < upper:
            return False
        if seq not in page:
            if reads and not await _check_page(db, w, reads):
                return False
            reads = []
            page = await _read_page(db, w.id, seq)
        read = page.get(seq)
        if (
            not read
            or read.revision != revision
            or not read.data.get("attempt")
            or digest(read.data) != link.get("digest")
        ):
            return False
        previous = read.data.get("previous")
        if (
            not isinstance(previous, dict)
            or type(previous.get("revision")) is not int
            or not 0 < previous["revision"] < revision
            or type(previous.get("ref")) is not int
            or not 0 < previous["ref"] < read.seq
            or previous["ref"] != read.data.get("ref")
            or (match_checkpoint and progress.get("cycle") != previous)
        ):
            return False
        reads.append(read)
        match_checkpoint = False
        upper, revision, progress = read.seq, previous["revision"], previous
    return not reads or await _check_page(db, w, reads)
