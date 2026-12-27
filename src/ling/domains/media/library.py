"""Video shelf. A suggestion is a request, an observation is evidence, a mark is local."""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime

import sqlalchemy as sa
from sqlalchemy.ext.asyncio import AsyncSession

from ling.infra.memory_privacy import has_open_purge
from ling.infra.models import Subject
from ling.infra.security import new_id
from ling.infra.video_library import VideoItem, VideoObservation, VideoSuggestion


@dataclass(frozen=True)
class Source:
    platform: str
    key: str
    title: str
    author: str
    details: dict
    start_sec: int = 0

    def preview(self) -> dict:
        return {
            "title": self.title, "author": self.author, "details": self.details,
            "start_sec": self.start_sec,
        }


class ShelfChanged(Exception):
    pass


async def lock_shelf(db: AsyncSession, actor: str) -> None:
    # Only serialize short writes, never provider or model I/O.
    await db.execute(sa.text("SELECT pg_advisory_xact_lock(hashtextextended(:key, 0))"),
                     {"key": f"video-library:{actor}"})


async def generation(db: AsyncSession, subject: str, *, expected: int | None = None) -> int:
    query = sa.select(Subject.forget_generation).where(Subject.id == subject)
    if expected is not None:
        query = query.with_for_update()
    current = await db.scalar(query)
    if (current is None or (expected is not None and expected != current)
            or await has_open_purge(db, subject_id=subject)):
        raise ShelfChanged("私人资料已变更，请刷新后再操作")
    return current


async def find_or_create(
    db: AsyncSession, actor: str, subject: str, source: Source,
) -> tuple[VideoItem, bool]:
    # Caller owns the shelf lock or the unique source's row.
    item = await db.scalar(sa.select(VideoItem).where(
        VideoItem.actor_id == actor, VideoItem.subject_id == subject,
        VideoItem.platform == source.platform, VideoItem.source_key == source.key,
    ).with_for_update())
    if item:
        return item, False
    item = VideoItem(
        id=new_id("video"), actor_id=actor, subject_id=subject, platform=source.platform,
        source_key=source.key, title=source.title[:240], author=source.author[:120],
        details=source.details,
    )
    db.add(item)
    await db.flush()
    return item, True


def saved_starts(item: VideoItem) -> list[int]:
    if not item.saved or item.details["kind"] != "bilibili":
        return []
    return item.details.get("saved_starts") or [0]


def save_at(item: VideoItem, position: int) -> bool:
    if item.details["kind"] != "bilibili":
        changed = not item.saved
    else:
        points = saved_starts(item)
        changed = position not in points
        if changed:
            item.details = {**item.details, "saved_starts": sorted([*points, position])}
    item.saved = True
    return changed


async def add(
    db: AsyncSession, actor: str, subject: str, source: Source, *, action: str, message: str,
) -> tuple[VideoItem, bool]:
    item, created = await find_or_create(db, actor, subject, source)
    changed = False
    if action == "suggest":
        if item.hidden:
            raise ShelfChanged("这条已设为不再推荐，请先在片库恢复")
        if item.details.get("kind") == "link":
            raise ShelfChanged("这条只能保存原站链接，尚无可以交给她的内容")
        pick = await db.scalar(sa.select(VideoSuggestion).where(
            VideoSuggestion.item_id == item.id, VideoSuggestion.start_sec == source.start_sec,
        ))
        if pick is None:
            db.add(VideoSuggestion(
                id=new_id("suggest"), item_id=item.id, message=message,
                start_sec=source.start_sec, state="pending",
            ))
            changed = True
        elif pick.state != "pending" or pick.message != message:
            pick.message, pick.state = message, "pending"
            changed = True
    elif action == "save":
        changed = save_at(item, source.start_sec)
    details = dict(source.details)
    if page := item.details.get("popular_page"):
        details["popular_page"] = page
    if points := saved_starts(item):
        details["saved_starts"] = points
    if item.details != details or item.title != source.title or item.author != source.author:
        item.details, item.title, item.author = details, source.title[:240], source.author[:120]
        changed = True
    if changed and not created:
        item.revision += 1
    await db.flush()
    return item, created or changed


def query_items(actor: str, subject: str, platform: str):
    return sa.select(VideoItem).where(
        VideoItem.actor_id == actor, VideoItem.platform == platform,
        VideoItem.subject_id.in_([subject, ""]),
    )


def matches(term: str):
    return sa.or_(*(
        field.icontains(term, autoescape=True) for field in (
            VideoItem.title, VideoItem.author, VideoItem.details["part_title"].as_string(),
            VideoItem.details["bvid"].as_string(), VideoItem.details["id"].as_string(),
        )
    ))


def _display(evidence: dict) -> dict:
    return {k: v for k, v in evidence.items() if k not in {"digest", "samples_ms", "adjacent", "last_unread_sec"}}


def visible_evidence(row: VideoObservation) -> dict:
    return {
        "activity_id": row.activity_id, "at": row.created_at, "id": row.id, "can_review": bool(row.persona_id),
        "evidence": _display(row.evidence),
    }


async def latest(db: AsyncSession, items: list[VideoItem]) -> dict[str, dict]:
    ids = [item.id for item in items if item.last_seen_at]
    if not ids:
        return {}
    seen = VideoObservation
    rows = await db.scalars(sa.select(seen).where(seen.item_id.in_(ids)).distinct(seen.item_id).order_by(
        seen.item_id, seen.created_at.desc(), seen.id.desc(),
    ))
    return {row.item_id: visible_evidence(row) for row in rows}


async def history(
    db: AsyncSession, *, actor: str, subject: str, platform: str, term: str, kind: str | None,
    source: str | None, start: datetime | None, end: datetime | None, before: str | None, limit: int,
) -> dict:
    """Filter individual receipts. A frame yesterday does not prove a frame today."""
    seen = VideoObservation
    origin = sa.case(
        (VideoItem.details["popular_page"].as_integer().is_not(None), "popular"),
        (VideoItem.subject_id == "", "autonomous"), else_="owner",
    )
    query = query_items(actor, subject, platform).add_columns(seen, origin).join(seen)
    if term:
        query = query.where(matches(term))
    if kind:
        query = query.where(seen.evidence["kind"].as_string() == kind)
    if source:
        query = query.where(origin == source)
    if start:
        query = query.where(seen.created_at >= start)
    if end:
        query = query.where(seen.created_at < end)
    if before:
        anchor = (await db.execute(query.where(seen.id == before))).one_or_none()
        if not anchor:
            raise ShelfChanged("记录已更新，请从头查看")
        query = query.where(sa.tuple_(seen.created_at, seen.id) < (anchor[1].created_at, before))
    rows = (await db.execute(query.order_by(seen.created_at.desc(), seen.id.desc()).limit(limit + 1))).all()
    return {
        "items": [
            {**visible_evidence(record), "item_id": item.id, "title": item.title, "author": item.author,
             "source": label, "page": item.details.get("page"), "part_title": item.details.get("part_title"),
             "hidden": item.hidden}
            for item, record, label in rows[:limit]
        ],
        "next": rows[limit - 1][1].id if len(rows) > limit else None,
    }


def pending():
    return sa.exists().where(VideoSuggestion.item_id == VideoItem.id, VideoSuggestion.state == "pending")


def unfinished():
    return sa.or_(*(VideoItem.progress[k]["more"].as_boolean() for k in ("frames", "subtitles", "album")))


def waiting():
    return sa.and_(
        ~VideoItem.hidden, VideoItem.details["kind"].as_string() != "link",
        sa.or_(pending(), unfinished(), sa.and_(VideoItem.saved, VideoItem.last_seen_at.is_(None))),
    )


async def activity_links(
    db: AsyncSession, *, actor: str, subject: str, activities: list[str],
) -> dict[str, list[dict]]:
    """Only link retained, visible observations. Never copy notes, frames or pending picks into a day."""
    if not activities or not subject or await has_open_purge(db, subject_id=subject):
        return {}
    seen = VideoObservation
    rows = await db.execute(sa.select(
        seen.activity_id, VideoItem.id, VideoItem.platform, VideoItem.title,
        VideoItem.details["page"].as_integer(), sa.func.count(seen.id),
    ).join_from(seen, VideoItem).where(
        seen.activity_id.in_(activities), VideoItem.actor_id == actor,
        VideoItem.subject_id.in_([subject, ""]), ~VideoItem.hidden,
    ).group_by(seen.activity_id, VideoItem.id).order_by(sa.func.max(seen.created_at).desc(), VideoItem.id))
    links: dict[str, list[dict]] = {}
    for activity, item, platform, title, page, count in rows:
        links.setdefault(activity, []).append({
            "item_id": item, "platform": platform, "title": title, "page": page, "batches": count,
        })
    return links


async def picks_for(db: AsyncSession, items: list[VideoItem]) -> dict[str, list[VideoSuggestion]]:
    if not items:
        return {}
    result: dict[str, list[VideoSuggestion]] = {}
    for pick in await db.scalars(sa.select(VideoSuggestion).where(
        VideoSuggestion.item_id.in_([i.id for i in items])
    ).order_by(VideoSuggestion.created_at, VideoSuggestion.id)):
        result.setdefault(pick.item_id, []).append(pick)
    return result


def present(item: VideoItem, picks: list[VideoSuggestion]) -> dict:
    # Don't expose account keys, source fingerprints, candidate claims or raw vendor responses.
    return {
        "id": item.id, "platform": item.platform, "revision": item.revision,
        "title": item.title, "author": item.author, "details": item.details,
        "origin": "owner" if item.subject_id else "autonomous",
        "saved": item.saved, "favorite": item.favorite, "hidden": item.hidden,
        "updated_at": item.updated_at, "last_seen_at": item.last_seen_at,
        "progress": {kind: _display(evidence) for kind, evidence in item.progress.items()},
        "suggestions": [
            {"id": p.id, "message": p.message, "start_sec": p.start_sec, "state": p.state}
            for p in picks
        ],
    }


async def change(
    db: AsyncSession, item: VideoItem, revision: int, action: str,
    suggestion_id: str | None = None, start_sec: int | None = None,
) -> None:
    if item.revision != revision:
        raise ShelfChanged("另一处已经更新了这条视频，请刷新后重试")
    if action == "remove":
        await db.delete(item)
        return
    if action == "save":
        save_at(item, 0)
    elif action == "unsave":
        points = saved_starts(item)
        if start_sec is not None and start_sec not in points:
            raise ShelfChanged("这个起点已移除，请刷新")
        remaining = [p for p in points if p != start_sec] if start_sec is not None else []
        item.saved = bool(remaining)
        item.details = {k: v for k, v in item.details.items() if k != "saved_starts"}
        if remaining:
            item.details = {**item.details, "saved_starts": remaining}
    elif action == "withdraw":
        pick = await db.get(VideoSuggestion, suggestion_id) if suggestion_id else None
        if not pick or pick.item_id != item.id or pick.state != "pending":
            raise ShelfChanged("这条建议已处理或已撤回")
        await db.delete(pick)
    else:
        field, value = {
            "favorite": ("favorite", True), "unfavorite": ("favorite", False),
            "hide": ("hidden", True), "unhide": ("hidden", False),
        }[action]
        setattr(item, field, value)
    item.revision += 1
    await db.flush()


def _positions(summary: dict, available: dict[int, float], after: int) -> None:
    # A deliberate seek leaves earlier holes. Show them separately from forward progress.
    later = [i for i in available if i >= after]
    earlier = [i for i in available if i < after]
    if later:
        summary["next_sec"] = available[min(later)]
    if earlier:
        summary["earlier_sec"] = available[min(earlier)]


def _subtitle_positions(summary: dict, previous: dict, evidence: dict) -> None:
    # Keep only the two neighbours of each gap. Replay and cumulative history can
    # merge different ranges without retaining the text or a full subtitle track.
    known = {**previous.get("adjacent", {}), **evidence.get("adjacent", {})}
    edges: set[int] = set()
    start = 0
    for first, end in [*summary["ranges"], (summary["total"], summary["total"])]:
        if start < first:
            edges.update((start, first - 1))
        start = end
    adjacent = {str(i): known[str(i)] for i in edges if str(i) in known}
    summary["adjacent"] = adjacent
    if edges and len(edges) == len(adjacent):
        summary["last_unread_sec"] = adjacent[str(max(edges))]
        _positions(summary, {int(i): t for i, t in adjacent.items()}, evidence["ranges"][-1][1])


def merge_progress(previous: dict, evidence: dict) -> dict:
    """Project the exact understood range. Never infer continuity between samples."""
    kind = evidence["kind"]
    summary = dict(evidence)
    if previous.get("digest") != evidence.get("digest"):
        previous = {}
    if kind == "frames":
        if previous and previous.get("samples_ms") != evidence["samples_ms"]:
            raise ShelfChanged("视频采样方案已变更")
        summary["seen_ms"] = sorted(set(previous.get("seen_ms", [])) | set(evidence["seen_ms"]))
        summary["more"] = any(t not in summary["seen_ms"] for t in summary["samples_ms"])
        unseen = {ms: ms / 1000 for ms in summary["samples_ms"] if ms not in summary["seen_ms"]}
        _positions(summary, unseen, evidence["seen_ms"][-1] + 1)
    if kind == "subtitles":
        ranges: list[list[int]] = []
        for start, end in sorted(previous.get("ranges", []) + evidence["ranges"]):
            if ranges and start <= ranges[-1][1]:
                ranges[-1][1] = max(ranges[-1][1], end)
            else:
                ranges.append([start, end])
        summary["ranges"] = ranges
        summary["count"] = sum(b - a for a, b in ranges)
        summary["more"] = summary["count"] < evidence["total"]
        _subtitle_positions(summary, previous, evidence)
    if kind == "album" and previous.get("page", 0) > evidence["page"]:
        summary = previous
    return summary


async def record(
    db: AsyncSession, item: VideoItem, *, receipt_id: str, activity_id: str,
    evidence: dict, at: datetime, persona_id: str | None = None, media_grant: tuple[int, int] | None = None,
) -> None:
    kind = evidence["kind"]
    summary = merge_progress(item.progress.get(kind, {}), evidence)
    item.progress = {**item.progress, kind: summary}
    item.last_seen_at = at
    item.revision += 1
    db.add(VideoObservation(
        id=receipt_id, item_id=item.id, activity_id=activity_id,
        evidence=evidence, created_at=at, persona_id=persona_id,
        media_grant=list(media_grant) if media_grant else None,
    ))
    await db.flush()
