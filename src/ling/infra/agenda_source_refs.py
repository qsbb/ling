"""Storage provenance shared by agenda and activity reads. No behavior policies here."""
from __future__ import annotations

import hashlib
import json
from collections.abc import Awaitable, Callable, Iterable
from datetime import UTC, datetime
from typing import TYPE_CHECKING

from sqlalchemy import or_, select

from ling.infra.models import AgendaObservationItemRow, ScheduleSegmentRow

if TYPE_CHECKING:
    from sqlalchemy.ext.asyncio import AsyncSession

ACTOR_FACT_LIMIT = 64
AUTHORED_REFERENCE_PREFIX = "agenda_fact:authored:"
MODULE_REFERENCE_PREFIX = "agenda_fact:module:"
PlanResolver = Callable[["AsyncSession", str, datetime, frozenset[str]], Awaitable[frozenset[str]]]
_resolve_modules: PlanResolver | None = None


def install_plan_resolver(resolve: PlanResolver) -> None:
    """The agenda supplies its own resolver. Processes without the source cannot use its derivatives."""
    global _resolve_modules
    _resolve_modules = resolve


def authored_inputs(values: Iterable[object] | None) -> frozenset[str]:
    return frozenset(
        ref for ref in values or ()
        if isinstance(ref, str) and ref.startswith((AUTHORED_REFERENCE_PREFIX, MODULE_REFERENCE_PREFIX))
    )


def authored_reference_token(actor: str, key: str, revision: str, status: str) -> str:
    identity = json.dumps((actor, key, revision, status), ensure_ascii=False, separators=(",", ":"))
    return AUTHORED_REFERENCE_PREFIX + hashlib.sha256(identity.encode()).hexdigest()


def source_timestamp(at: datetime | None) -> str:
    if at is None:
        return "unobserved"
    return (at if at.tzinfo else at.replace(tzinfo=UTC)).isoformat()


def authored_version(row: AgendaObservationItemRow) -> str:
    return f"{source_timestamp(row.created_at)}:{row.revision}:{source_timestamp(row.updated_at)}"


async def current_authored_references(
    db: AsyncSession, actor_id: str, now: datetime, references: Iterable[str] | None = None,
) -> frozenset[str]:
    """Resolve only requested modules. No list supplied means legacy author-only lookup."""
    modules: frozenset[str] = frozenset()
    if references is not None:
        links = authored_inputs(references)
        requested = frozenset(link for link in links if link.startswith(MODULE_REFERENCE_PREFIX))
        if requested and _resolve_modules is not None:
            modules = await _resolve_modules(db, actor_id, now, requested)
        if links == requested:
            return modules
    rows = (await db.scalars(select(AgendaObservationItemRow).where(
        AgendaObservationItemRow.actor_id == actor_id,
        AgendaObservationItemRow.enabled.is_(True),
        or_(AgendaObservationItemRow.valid_from.is_(None), AgendaObservationItemRow.valid_from <= now),
        or_(AgendaObservationItemRow.valid_until.is_(None), AgendaObservationItemRow.valid_until > now),
    ).order_by(AgendaObservationItemRow.updated_at.desc(), AgendaObservationItemRow.key)
    .limit(ACTOR_FACT_LIMIT).execution_options(populate_existing=True))).all()
    return modules | frozenset(
        authored_reference_token(actor_id, row.key, authored_version(row), str(row.content.get("status") or "known"))
        for row in rows if isinstance(row.content, dict) and row.content.get("status") in {None, "known", "unknown", "missing"}
    )


async def stale_schedule_observations(
    db: AsyncSession, *, actor_id: str, now: datetime, rows: Iterable[ScheduleSegmentRow] = (),
    segment_ids: Iterable[str] = (),
) -> frozenset[str]:
    """Resolve observation lineage along at most three supported layers."""
    known = {str(row.id): row for row in rows if row.actor_id == actor_id}
    requested = set(known) | set(segment_ids)
    missing = requested - known.keys()
    for _ in range(3):
        if missing:
            found = (await db.scalars(select(ScheduleSegmentRow).where(
                ScheduleSegmentRow.actor_id == actor_id, ScheduleSegmentRow.id.in_(missing),
            ))).all()
            known.update({str(row.id): row for row in found})
        missing = {str(row.parent_id) for row in known.values() if row.parent_id} - known.keys()
        if not missing:
            break
    refs = {key: authored_inputs(row.source_event_ids) for key, row in known.items()}
    current = await current_authored_references(db, actor_id, now, (ref for group in refs.values() for ref in group))
    unavailable = {key for key, linked in refs.items() if not linked <= current} | (requested - known.keys())
    unavailable.update(key for key, row in known.items() if row.parent_id and row.parent_id not in known)
    for _ in range(2):
        unavailable.update(key for key, row in known.items() if row.parent_id in unavailable)
    return frozenset(unavailable & requested)
