"""Owner-facing projections. The index never serializes evidence or text from a turn."""

from __future__ import annotations

from collections.abc import Callable
from datetime import datetime
from zoneinfo import ZoneInfo

from sqlalchemy import and_, func, or_, select
from sqlalchemy.ext.asyncio import AsyncSession

from ling.domains.memory.gist_history import eligible
from ling.domains.memory.gist_retries import retry_pending as retry_pending
from ling.domains.memory.gist_retries import summary
from ling.domains.memory.gist_store import schedule_history_page
from ling.domains.memory.purge import current_generation, has_open_purge
from ling.infra.gist_privacy import available_batch, not_folded
from ling.infra.models import MemoryGist as Gist
from ling.infra.models import MemoryGistBatch as Batch
from ling.infra.models import MemorySourceForgetMarker, Message, SessionPolicyRow, Subject, utcnow
from ling.ports.config import MemoryPolicy


def visible(subject: str, policy: MemoryPolicy, *, ready: bool = True) -> tuple:
    return (
        Batch.subject_id == subject, available_batch(ready=ready, retention_days=policy.max_retention_days),
    )


async def display_zone(db: AsyncSession, subject: str) -> ZoneInfo:
    from ling.config import get_settings
    from ling.settings.user_preferences import effective_user_timezone

    return ZoneInfo(await effective_user_timezone(
        db, subject_id=subject, env=get_settings().user_timezone,
    ))


def brief(item: Gist, batch: Batch, zone: ZoneInfo) -> dict:
    # Dates record when the subject talked about something. They are not
    # evidence of the time the underlying event actually happened.
    day = item.mentioned_at.astimezone(zone).date().isoformat()
    since = item.evidence.get("since") or (batch.basis or {}).get("since")
    start = datetime.fromisoformat(since).astimezone(zone).date().isoformat() if since else None
    return {
        "id": item.id, "title": item.title, "revision": batch.version, "kind": batch.kind,
        "visibility": batch.visibility, "mentioned_at": day,
        "since": start, "when": {"from": start or day, "to": day}, "precision": "day",
        "actions": ["open"], "relation": item.evidence.get("relationship"),
        "muted": item.muted, "edited": item.edited, "source_count": len(references(item)),
    }


def theme_projection():
    return and_(
        Batch.kind == "period", Gist.evidence["relationship"].astext == "impression",
        Gist.evidence.has_key("events"),
    )


async def paging_scope(db: AsyncSession, subject: str) -> tuple[int, str, int, int, datetime | None]:
    """Recheck the reader's privacy choices even when they return to the same mode."""
    access = await db.get(SessionPolicyRow, subject)
    # A single-source forget is independent of the full-purge generation.
    marker = MemorySourceForgetMarker
    count, last = (await db.execute(
        select(func.count(), func.max(marker.forgotten_at)).where(marker.subject_id == subject)
    )).one()
    return (
        await current_generation(db, subject),
        access.mode if access else "per_window", access.revision if access else 0, count, last,
    )


async def page(
    db: AsyncSession, subject: str, policy: MemoryPolicy, *, limit: int, offset: int, query: str = "",
    start: datetime | None = None, end: datetime | None = None, graph_events: bool = False,
    through: datetime | None = None,
    after: tuple[datetime, str] | None = None, cursor: Callable[[datetime, str], str] | None = None,
) -> dict:
    if policy.gist_mode != "active":
        return {
            "items": [], "total": 0, "offset": offset, "limit": limit, "has_more": False,
            "pending": 0, "retryable": 0, "oldest_pending_seconds": None,
        }
    stmt = select(Gist, Batch).join(Batch, Batch.id == Gist.batch_id).where(
        *visible(subject, policy), not_folded(subject, policy.max_retention_days),
    )
    if through:
        # A backfill can have a much earlier mention date. Keep new or edited
        # events for the next listing, and always apply current visibility.
        stmt = stmt.where(Gist.created_at <= through, Gist.updated_at <= through)
    if graph_events:
        stmt = stmt.where(theme_projection().is_not(True))
    if query:
        stmt = stmt.where(func.lower(func.concat_ws(" ", Gist.title, Gist.gist)).contains(
            query.lower(), autoescape=True,
        ))
    if start:
        stmt = stmt.where(Gist.mentioned_at >= start)
    if end:
        stmt = stmt.where(Gist.mentioned_at < end)
    total = await db.scalar(select(func.count()).select_from(stmt.subquery())) or 0
    if after:
        stamp, last_id = after
        stmt = stmt.where(or_(
            Gist.mentioned_at < stamp, and_(Gist.mentioned_at == stamp, Gist.id > last_id),
        ))
    rows = (await db.execute(
        stmt.order_by(Gist.mentioned_at.desc(), Gist.id).limit(limit + 1).offset(offset)
    )).all()
    zone = await display_zone(db, subject)
    items = [brief(item, batch, zone) for item, batch in rows[:limit]]
    progress = await summary(db, subject, policy)
    more = len(rows) > limit
    result: dict[str, object] = {
        "items": items, "total": total, "offset": offset, "limit": limit,
        "has_more": more, **progress,
    }
    if cursor:
        result["next_cursor"] = cursor(rows[limit - 1][0].mentioned_at, rows[limit - 1][0].id) if more else None
    return result


async def find(
    db: AsyncSession, subject: str, policy: MemoryPolicy, key: str, *, lock: bool = False,
) -> tuple[Gist, Batch] | None:
    if policy.gist_mode != "active":
        return None
    stmt = select(Gist, Batch).join(Batch, Batch.id == Gist.batch_id).where(
        Gist.id == key, *visible(subject, policy),
    )
    if lock:
        await db.scalar(select(Subject.id).where(Subject.id == subject).with_for_update())
        stmt = stmt.with_for_update()
    row = (await db.execute(stmt)).first()
    return (row[0], row[1]) if row else None


async def related_events(
    db: AsyncSession, subject: str, policy: MemoryPolicy, item: Gist, batch: Batch,
) -> list[dict]:
    """Open the underlying experiences only on an authorized period detail view."""
    ids = item.evidence.get("events") if batch.kind == "period" else None
    if not ids:
        return []
    parents = (batch.basis or {}).get("parents", {})
    rows = await db.execute(select(Gist, Batch).join(Batch, Batch.id == Gist.batch_id).where(
        Gist.id.in_(ids), Batch.id.in_(parents), Batch.kind.in_(("live", "history")),
        Batch.window_id == batch.window_id, *visible(subject, policy),
    ).order_by(Gist.mentioned_at, Gist.id))
    zone = await display_zone(db, subject)
    return [
        brief(event, parent, zone) for event, parent in rows if parents.get(parent.id) == parent.version
    ]


async def detail(db: AsyncSession, subject: str, policy: MemoryPolicy, item: Gist, batch: Batch) -> dict:
    result = {**brief(item, batch, await display_zone(db, subject)), "gist": item.gist, "detail": item.detail}
    if timing := item.evidence.get("time_window"):
        result["time_source"] = references(item).index(timing["source"])
    if batch.kind == "period" and item.evidence.get("relationship") != "impression":
        result["related"] = await related_events(db, subject, policy, item, batch)
    return result


def references(item: Gist) -> list[str]:
    timing = item.evidence.get("time_window")
    return list(dict.fromkeys(
        [mid for refs in item.evidence["gist"] for mid in refs]
        + item.evidence["title"] + item.evidence["detail"]
        + ([timing["source"], timing["request"]] if timing else [])
    ))


async def prepare_history(db: AsyncSession, subject: str, policy: MemoryPolicy) -> int:
    """Opt-in, one bounded page of retained, attributable utterances. Never trust summaries."""
    await db.scalar(select(Subject.id).where(Subject.id == subject).with_for_update())
    if await has_open_purge(db, subject_id=subject):
        return 0
    rows = (await db.execute(
        (await eligible(db, subject, policy, utcnow())).order_by(Message.created_at.desc(), Message.id).limit(32)
    )).all()
    return await schedule_history_page(
        db, rows=((msg, window) for msg, window in reversed(rows)), subject_id=subject, policy=policy,
    )
