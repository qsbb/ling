"""Explain inventory eligibility separately from ranking or an actual model request."""

from __future__ import annotations

from sqlalchemy import func, literal, select
from sqlalchemy.ext.asyncio import AsyncSession

from ling.domains.audience import AudienceSnapshot
from ling.infra.group_identity import current_sources
from ling.infra.memory_privacy import has_open_purge, verified_archive
from ling.infra.models import GroupSource, MemoryImportForgetMarker, MemoryRow, Window, utcnow


def group_targets(subject: str, actor: str):
    # A source displayed in the archive need not be a possible live audience.
    return current_sources().with_only_columns(Window).where(
        Window.subject_id == subject, Window.actor_id == actor, Window.archived.is_(False),
        Window.origin_status == "known", GroupSource.evidence == "native",
        GroupSource.excluded.is_(False),
    ).order_by(Window.updated_at.desc(), Window.id)


async def inventory(
    db: AsyncSession, snapshot: AudienceSnapshot, *, history_status: str | None = None,
) -> dict:
    """Count only this login's own unresolved or active imports. Never emit their raw references."""
    if await has_open_purge(db, subject_id=snapshot.subject_id):
        return {"state": "clearing"}
    if not snapshot.allows_long_term_memory():
        return {"state": "isolated"}
    if snapshot.is_group:
        return {
            "state": "group", "history": history_status,
            "originals": len(snapshot.whole_group_source_ids), "other_routes": len(snapshot.group_origins),
            "other_originals": sum(len(ids) for _, ids in snapshot.group_origins),
        }
    access = snapshot.private
    now = utcnow()
    m = MemoryRow
    home = [m.import_source["target_actor"].as_string() == access.actor,
            m.import_source["target_persona"].as_string() == access.persona] if access else []
    confirmed = verified_archive(snapshot.subject_id)
    admitted = access.predicate() if access else literal(True)
    # MATERIALIZED keeps both the manifest and the credential check independent
    # of the number of counters in the view. The result contains no memory text.
    candidates = select(
        m.kind, confirmed.label("verified"), admitted.label("admitted"),
    ).where(
        m.subject_id == snapshot.subject_id, m.import_key.is_not(None),
        m.visibility == "subject_private", m.source_visibility == "subject_private", *home,
        m.archived_at.is_(None), m.retracted.is_(False), m.superseded_by.is_(None),
        m.created_at <= now, m.created_at + func.make_interval(0, 0, 0, m.retention_days) > now,
        (m.valid_from.is_(None) | (m.valid_from <= now)), (m.valid_until.is_(None) | (m.valid_until > now)),
        m.archive_reason.is_distinct_from("source_restricted"),
        ~select(MemoryImportForgetMarker.source_key).where(
            MemoryImportForgetMarker.source_key == m.import_key,
        ).exists(),
    ).cte("originals").prefix_with("MATERIALIZED")
    c = candidates.c
    allowed = c.verified & c.admitted
    totals = (await db.execute(select(
        func.count().label("total"),
        func.count().filter(c.verified.is_not(True)).label("proof_missing"),
        func.count().filter(c.verified & c.admitted.is_not(True)).label("not_shared"),
        func.count().filter(allowed).label("in_scope"),
        func.count().filter(allowed & (c.kind == "assertion")).label("statements"),
    ))).mappings().one()
    return {
        "state": "private", "mode": snapshot.mode.value, "cross_device": snapshot.cross_device_granted,
        "directions": len(access.grants) if access else None, "imports": dict(totals),
    }
