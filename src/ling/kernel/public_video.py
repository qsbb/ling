"""Keep an actor's independently discovered frame receipts separate from private suggestions."""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime

import sqlalchemy as sa
from sqlalchemy.ext.asyncio import AsyncSession

from ling.domains.media import library
from ling.domains.world.bili_video import VideoRef, parse_video_url
from ling.infra.video_library import VideoItem, VideoObservation


@dataclass(frozen=True)
class Cursor:
    item_id: str
    revision: int
    progress: dict


def _base(actor: str):
    # No owner subject in this query. Private notes and private views cannot become a search signal.
    return sa.select(VideoItem).where(
        VideoItem.actor_id == actor, VideoItem.subject_id == "", VideoItem.platform == "bilibili",
    )


def _cursor(item: VideoItem, ref: VideoRef) -> Cursor:
    previous = item.progress.get("frames", {})
    if item.hidden or not previous:
        return Cursor(item.id, item.revision, {})
    # Public discovery starts at the beginning. Never jump across an unobserved gap.
    seen = set(previous["seen_ms"])
    plan = previous["samples_ms"]
    offset = next((i for i, ms in enumerate(plan) if ms not in seen), len(plan))
    return Cursor(item.id, item.revision, {
        "end": offset, "url": ref.url, "digest": previous["digest"], "cid": item.details["cid"],
        "samples_ms": plan, "more": offset < len(plan),
    })


async def cursors(db: AsyncSession, actor: str, hits: list[dict]) -> dict[int, Cursor]:
    refs = {i: ref for i, hit in enumerate(hits, 1)
            if (ref := parse_video_url(hit.get("url", ""))) and ref.bvid}
    if not refs:
        return {}
    query = _base(actor).where(VideoItem.details["bvid"].as_string().in_(
        [r.bvid for r in refs.values()]
    )).order_by(VideoItem.updated_at.desc(), VideoItem.id)
    items: dict[tuple[str, int], VideoItem] = {}
    for item in await db.scalars(query):
        items.setdefault((item.details["bvid"], item.details["page"]), item)
    return {i: _cursor(item, ref) for i, ref in refs.items()
            if ref.bvid and (item := items.get((ref.bvid, ref.page or 1)))}


async def retained(db: AsyncSession, row, records: list[dict]) -> bool:
    # Legacy activity receipts predate the shelf. A removed tracked source cannot be replayed from a checkpoint.
    ids = [r["receipt_ref"] for r in records if r.get("reading", {}).get("tracked")]
    if not ids:
        return True
    count = await db.scalar(sa.select(sa.func.count()).select_from(VideoObservation).join(VideoItem).where(
        VideoObservation.activity_id == row.id, VideoObservation.id.in_(ids),
        VideoItem.actor_id == row.actor_id, VideoItem.subject_id == "", VideoItem.platform == "bilibili",
        ~VideoItem.hidden,
    ))
    return count == len(ids)


async def publish(db: AsyncSession, row, observation, lease, now: datetime) -> bool:
    before: Cursor | None = lease.cursor
    proof = observation["reading"]
    hit = observation["items"][proof["result"] - 1]
    ref = parse_video_url(proof["url"])
    if not ref or not ref.bvid:
        return False
    await library.lock_shelf(db, row.actor_id)
    latest = (await cursors(db, row.actor_id, [hit])).get(1)
    if latest != before or (before and not before.progress):
        return False
    source = library.Source(
        "bilibili", f"{ref.bvid}:{proof['cid']}", hit.get("title", "") or ref.bvid, hit.get("author", ""),
        {
            "kind": "bilibili", "bvid": ref.bvid, "cid": proof["cid"], "page": ref.page or 1,
            "url": ref.url, "part_title": proof["part_title"], "duration_sec": proof["duration_sec"],
        },
    )
    item, _ = await library.find_or_create(db, row.actor_id, "", source)
    if item.hidden:
        return False
    evidence = {k: proof[k] for k in ("kind", "note", "digest", "more", "samples_ms", "seen_ms")}
    await library.record(db, item, receipt_id=observation["receipt_ref"], activity_id=row.id,
                         evidence=evidence, at=now, persona_id=lease.persona_id)
    return True
