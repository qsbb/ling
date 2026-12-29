"""Map the same owner-visible projections to the sky without loading chat transcripts."""

from __future__ import annotations

from datetime import datetime

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from ling.domains.memory import gist_library as library
from ling.domains.memory.purge import has_open_purge
from ling.infra.gist_privacy import not_folded
from ling.infra.models import MemoryGist as Gist
from ling.infra.models import MemoryGistBatch as Batch
from ling.ports.config import MemoryPolicy


def node(item: dict) -> dict:
    return {
        "id": f"{item['id']}-r{item['revision']}", "node_type": "event", "summary": item["title"],
        "summary_origin": "gist", "source_visibility": item["visibility"], "source_window_id": None,
        "occurred_start": item["mentioned_at"], "occurred_end": item["mentioned_at"],
        "source_event_ids": [], "source_ids": [], "source_count": item["source_count"], "confidence": None,
    }


async def themes(
    db: AsyncSession, subject: str, policy: MemoryPolicy, *,
    start: datetime | None, end: datetime | None, key: str | None = None,
    through: library.ListingCutoff | None = None,
) -> list[dict]:
    from ling.domains.memory import gist_links

    if policy.gist_mode != "active":
        return []
    results = []
    if not key or not key.startswith("link_"):
        results = await _periods(db, subject, policy, start=start, end=end, key=key, through=through)
        if key:
            return results
    links = await gist_links.groups(
        db, subject, policy.max_retention_days, start=start, end=end, through=through,
    )
    if not links:
        return results
    zone = await library.display_zone(db, subject)
    for link in links:
        ref = link.key()
        if key and ref != key:
            continue
        events = [node(library.brief(e, b, zone)) for e, b in link.members]
        theme = {
            "id": ref, "node_type": "theme", "summary": link.label,
            "summary_origin": "shared_" + link.reason, "source_visibility": "subject_private",
            "source_window_id": None, "period_start": events[0]["occurred_start"],
            "period_end": events[-1]["occurred_end"], "topic_terms": [link.label], "confidence": None,
            "event_ids": [item["id"] for item in events],
        }
        if key:
            theme["events"] = [dict(item, sources=[]) for item in events]
        results.append(theme)
    return results


async def _periods(
    db: AsyncSession, subject: str, policy: MemoryPolicy, *,
    start: datetime | None, end: datetime | None, key: str | None = None,
    through: library.ListingCutoff | None = None,
) -> list[dict]:
    """An impression groups its own evidence, never incidental sentences in the same batch."""
    if policy.gist_mode != "active":
        return []
    stmt = select(Gist, Batch).join(Batch, Batch.id == Gist.batch_id).where(
        *library.visible(subject, policy), library.theme_projection(),
    )
    if through:
        stmt = stmt.where(through.includes())
    if key is not None:
        item_id = key.rpartition("-r")[0]
        stmt = stmt.where(Gist.id == item_id)
    if start:
        stmt = stmt.where(Gist.mentioned_at >= start)
    if end:
        stmt = stmt.where(Gist.mentioned_at < end)
    rows = (await db.execute(stmt.order_by(Gist.mentioned_at.desc(), Gist.id))).all()
    ids = {eid for event, _ in rows for eid in event.evidence["events"]}
    if not ids:
        return []
    # Resolve the entire visible set in one additional query, including members
    # off this page. Partial authorization must not expose the theme title.
    members = select(Gist, Batch).join(Batch, Batch.id == Gist.batch_id).where(
        *library.visible(subject, policy), Gist.id.in_(ids), Gist.muted.is_(False),
        Batch.kind.in_(("live", "history", "archive")), not_folded(subject, policy.max_retention_days),
    )
    if through:
        members = members.where(through.includes())
    if start:
        members = members.where(Gist.mentioned_at >= start)
    if end:
        members = members.where(Gist.mentioned_at < end)
    lookup = {event.id: (event, parent) for event, parent in await db.execute(members)}
    zone = await library.display_zone(db, subject)
    results = []
    for entry, batch in rows:
        theme_id = f"{entry.id}-r{batch.version}"
        if key is not None and key != theme_id:
            continue
        expected = (batch.basis or {}).get("parents", {})
        event_ids = entry.evidence["events"]
        if len(set(event_ids)) < 2 or not all(eid in lookup for eid in event_ids):
            continue
        related = [lookup[eid] for eid in event_ids]
        if any(b.window_id != batch.window_id or b.version != expected.get(b.id) for _, b in related):
            continue
        related.sort(key=lambda pair: (pair[0].mentioned_at, pair[0].id))
        events = [node(library.brief(e, b, zone)) for e, b in related]
        theme = {
            "id": theme_id, "node_type": "theme", "summary": entry.title,
            "summary_origin": "followup" if entry.evidence.get("relationship") == "followup" else "period_gist",
            "source_visibility": batch.visibility,
            "source_window_id": None, "period_start": events[0]["occurred_start"],
            "period_end": events[-1]["occurred_end"], "topic_terms": [], "confidence": None,
            "event_ids": [item["id"] for item in events],
        }
        if key is not None:
            theme["events"] = [dict(item, sources=[]) for item in events]
            theme["experience"] = await library.detail(db, subject, policy, entry, batch)
        results.append(theme)
    return results


async def graph_page(
    db: AsyncSession, subject: str, policy: MemoryPolicy, *, limit: int, offset: int,
    start: datetime | None, end: datetime | None, part: str | None, through: library.ListingCutoff | None = None,
    atlas: bool = False,
) -> dict:
    state = "purging" if await has_open_purge(db, subject_id=subject) else "ready"
    grouped = [] if part == "events" or state == "purging" else await themes(
        db, subject, policy, start=start, end=end, through=through,
    )
    if part == "themes":
        result = {"part": part, "state": state, "themes": grouped, "total_themes": len(grouped)}
        if atlas and state == "ready" and policy.gist_mode == "active":
            zone = await library.display_zone(db, subject)
            stmt = library.listing(
                subject, policy, start=start, end=end, through=through, graph_events=True,
            ).with_only_columns(Gist.id, Batch.version, Gist.mentioned_at, Gist.title)
            result["points"] = [
                (f"{gid}-r{revision}", at.astimezone(zone).date().isoformat(), title)
                for gid, revision, at, title in await db.execute(stmt.order_by(Gist.mentioned_at.desc(), Gist.id))
            ]
        return result
    data = await library.page(
        db, subject, policy, limit=limit, offset=offset, start=start, end=end, graph_events=True, through=through,
    )
    events = [node(item) for item in data["items"]]
    result = {
        "graph_version": "gist-v1", "pending": data["pending"], "retryable": data["retryable"],
        "oldest_pending_seconds": data.get("oldest_pending_seconds"),
        "generated_at": None, "events": events,
        "gist_mode": policy.gist_mode, "gist_processing": policy.can_consolidate,
        "total_events": data["total"], "limit": limit, "offset": offset, "has_more": data["has_more"],
        "state": state,
    }
    if part == "events":
        return {"part": part, **result}
    linked = {eid for theme in grouped for eid in theme["event_ids"]}
    return {
        **result, "themes": grouped, "total_themes": len(grouped),
        "unclustered_event_ids": [e["id"] for e in events if e["id"] not in linked],
    }
