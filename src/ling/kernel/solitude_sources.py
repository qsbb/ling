"""Own life and workshop material, without opening conversations or any external tool."""

from __future__ import annotations

import hashlib
import json
from dataclasses import dataclass

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from ling.config import Settings
from ling.domains.desktop import local_workshop
from ling.domains.memory.recall import _bm25_scores
from ling.infra.models import ActivityRow, ScheduleSegmentRow

# Only a bounded selection is quoted. Explicit lookup can search older versions
# in the authorised workshop inventory, using no other model or search provider.
MAX_EXCERPTS = 3
MAX_SOURCES = 64


@dataclass(frozen=True)
class Original:
    key: str
    digest: str
    material: dict


def _work(settings: Settings, file: str) -> Original | None:
    try:
        receipt = local_workshop.read_work(settings.data_dir, settings.actor_id, file)
    except (ValueError, FileNotFoundError):
        return None
    return Original("work:" + file, receipt["sha256"], {
        "自己的作品": receipt["text"], "只读到前一部分": receipt["truncated"],
    })


def works(settings: Settings, *, query: str = "", skip: set[str] | None = None) -> list[Original]:
    try:
        files = local_workshop.inventory(settings.data_dir, settings.actor_id)
    except (OSError, ValueError):
        return []
    candidates = []
    for file in files:
        if skip and "work:" + file in skip:
            continue
        try:
            item = _work(settings, file)
        except OSError:
            continue
        if item:
            candidates.append(item)
        if not query and len(candidates) == MAX_EXCERPTS:
            break
    if not query:
        return candidates
    scores = _bm25_scores(query, [(m.key, m.material["自己的作品"]) for m in candidates])
    return sorted(
        (m for m in candidates if scores.get(m.key, 0) > 0),
        key=lambda m: scores[m.key], reverse=True,
    )[:MAX_EXCERPTS]


async def activity(
    db: AsyncSession, settings: Settings, activity_id: str, *, lock: bool = False,
) -> Original | None:
    """Only the start of an unbound personal slot is witnessed, not the goal's completion."""
    segment_id = await db.scalar(select(ActivityRow.schedule_segment_id).where(
        ActivityRow.id == activity_id, ActivityRow.actor_id == settings.actor_id,
    ))
    if not segment_id:
        return None
    # Use the same segment -> activity order as the boundary worker.
    block = await db.get(ScheduleSegmentRow, segment_id, with_for_update=lock)
    row = await db.get(ActivityRow, activity_id, with_for_update=lock)
    if (not block or not row or row.actor_id != settings.actor_id or row.intent_id
            or not row.started_at or row.schedule_segment_id != segment_id
            or row.state in {"cancelled", "failed"}
            or not set(row.source_event_ids or ()).issubset({
                f"schedule_segment:{block.id}", f"plan:{block.plan_id}",
            })):
        return None
    material = {"时段开始": row.started_at.isoformat(), "当时的计划（完成情况未知）": block.title}
    sources: list[object] = [row.actor_id, row.id, row.visibility, block.id, material]
    seen: set[str] = set()
    while block:
        if (block.id in seen or block.actor_id != settings.actor_id or block.status != "current"
                or block.visibility not in {None, "actor_private", "public"}
                or block.intention_id or block.anchor_kind == "commitment"):
            return None
        seen.add(block.id)
        # Conversation, private calendar and commitment lineage is ineligible.
        if any(not isinstance(ref, str) or not ref.startswith(("refine:", "reason:")) for ref in block.source_event_ids or []):
            return None
        sources.append((block.id, block.visibility, block.source_event_ids))
        if not block.parent_id:
            break
        block = await db.get(ScheduleSegmentRow, block.parent_id, with_for_update=lock)
        if not block:
            return None
    digest = hashlib.sha256(json.dumps(sources).encode()).hexdigest()
    return Original("slot:" + activity_id, digest, material)


async def available(
    db: AsyncSession, settings: Settings, sources: dict[str, str], *, lock: bool = False,
) -> bool | None:
    for key, digest in sorted(sources.items()):
        kind, _, ident = key.partition(":")
        if kind == "work":
            try:
                material = _work(settings, ident)
            except OSError:
                return None
        elif kind == "slot":
            material = await activity(db, settings, ident, lock=lock)
        else:
            return False
        if not material or material.digest != digest:
            return False
    return True
