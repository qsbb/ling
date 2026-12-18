"""Storage provenance shared by agenda and activity reads. No behavior policies here."""
from __future__ import annotations

import hashlib
import json
from collections.abc import Iterable
from datetime import UTC, datetime
from typing import TYPE_CHECKING

from sqlalchemy import or_, select

from ling.infra.models import AgendaObservationItemRow, ScheduleSegmentRow

if TYPE_CHECKING:
    from sqlalchemy.ext.asyncio import AsyncSession

ACTOR_FACT_LIMIT = 64
AUTHORED_REFERENCE_PREFIX = "agenda_fact:authored:"


def authored_inputs(values: Iterable[object] | None) -> frozenset[str]:
    return frozenset(ref for ref in values or () if isinstance(ref, str) and ref.startswith(AUTHORED_REFERENCE_PREFIX))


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
    db: AsyncSession, actor_id: str, now: datetime,
) -> frozenset[str]:
    """Check opaque links for owner reads without invoking unrelated sources."""
    rows = (await db.scalars(select(AgendaObservationItemRow).where(
        AgendaObservationItemRow.actor_id == actor_id,
        AgendaObservationItemRow.enabled.is_(True),
        or_(AgendaObservationItemRow.valid_from.is_(None), AgendaObservationItemRow.valid_from <= now),
        or_(AgendaObservationItemRow.valid_until.is_(None), AgendaObservationItemRow.valid_until > now),
    ).order_by(AgendaObservationItemRow.updated_at.desc(), AgendaObservationItemRow.key)
    .limit(ACTOR_FACT_LIMIT).execution_options(populate_existing=True))).all()
    return frozenset(
        authored_reference_token(actor_id, row.key, authored_version(row), str(row.content.get("status") or "known"))
        for row in rows if isinstance(row.content, dict) and row.content.get("status") in {None, "known", "unknown", "missing"}
    )


async def stale_schedule_observations(
    db: AsyncSession, *, actor_id: str, now: datetime, rows: Iterable[ScheduleSegmentRow] = (),
    segment_ids: Iterable[str] = (),
) -> frozenset[str]:
    """Resolve authored dependency lineage along at most three supported layers."""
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
    if not any(refs.values()) and requested <= known.keys():
        return frozenset()
    current = await current_authored_references(db, actor_id, now) if any(refs.values()) else frozenset()
    unavailable = {key for key, linked in refs.items() if not linked <= current} | (requested - known.keys())
    for _ in range(2):
        unavailable.update(key for key, row in known.items() if row.parent_id in unavailable)
    return frozenset(unavailable & requested)
