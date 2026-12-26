"""Own life and workshop material, without opening conversations or any external tool."""

from __future__ import annotations

import hashlib
import json
from dataclasses import dataclass
from datetime import datetime, timedelta

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from ling.config import Settings
from ling.domains.desktop import local_workshop
from ling.domains.evidence import EvidenceKind, activity_evidence_kind
from ling.domains.memory.recall import _bm25_scores
from ling.infra.models import ActivityRow, Persona, ScheduleSegmentRow, utcnow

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
    digests = set()
    for file in files:
        if skip and "work:" + file in skip:
            continue
        try:
            item = _work(settings, file)
        except OSError:
            continue
        if item and item.digest not in digests:
            candidates.append(item)
            digests.add(item.digest)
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
    from ling.domains.evidence_kinds import (
        SCHEDULE_CHOICE,
        SCHEDULE_STEP,
        schedule_choice,
        schedule_sources,
    )
    from ling.infra.agenda_source_refs import stale_schedule_observations

    choice = schedule_choice(row)
    handoff = choice in {"reflect", "reread", "work", "act"}
    if (not block or not row or row.actor_id != settings.actor_id or row.intent_id
            or row.schedule_segment_id != segment_id
            or not (row.state == "proposed" or handoff or (row.started_at and row.state not in {"cancelled", "failed"}))
            or not set(row.source_event_ids or ()).issubset({
                f"schedule_segment:{block.id}", f"plan:{block.plan_id}",
                *([f"{SCHEDULE_CHOICE}{choice}"] if handoff else []),
                *(f"{SCHEDULE_STEP}{item}" for item in schedule_sources(row)[1:]),
            })):
        return None
    if await stale_schedule_observations(
        db, actor_id=settings.actor_id, now=utcnow(), rows=[block], segment_ids=schedule_sources(row),
    ):
        return None
    material = {"时段开始": (row.started_at or block.start_at).isoformat(), "当时的计划（完成情况未知）": block.title}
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


def readable(settings: Settings, *, skip: set[str] | None = None) -> list[str]:
    """A small menu of candidates. Listing does not open or mark anything read."""
    try:
        files = local_workshop.inventory(settings.data_dir, settings.actor_id)
    except (OSError, ValueError):
        return []
    return [f for f in files if "work:" + f not in (skip or set())][:MAX_EXCERPTS]


def one_work(settings: Settings, file: str) -> Original | None:
    try:
        return _work(settings, file)
    except OSError:
        return None


def gap_original(settings: Settings, boundary_id: str, entry: dict) -> Original:
    """Hash the original offer, never a guessed completed activity or current event lease."""
    raw = {
        "actor": settings.actor_id, "boundary": boundary_id,
        **{k: entry.get(k) for k in ("start_at", "end_at", "plan_day", "timezone", "reflection_generation")},
    }
    digest = hashlib.sha256(json.dumps(raw, default=str, sort_keys=True).encode()).hexdigest()
    return Original("gap:" + boundary_id, digest, {})


async def verified_draft(
    db: AsyncSession, settings: Settings, *, activity_id: str | None = None, prior_id: str | None = None,
    now: datetime | None = None,
) -> Original | None:
    """The observed save is a fact. The derived wording is never an independent source."""
    query = select(ActivityRow).where(
        ActivityRow.actor_id == settings.actor_id, ActivityRow.visibility == "actor_private",
        ActivityRow.origin == "tool_receipt", ActivityRow.kind == "writing", ActivityRow.state == "completed",
        ActivityRow.checkpoint["solitude_draft"].is_not(None), ActivityRow.ended_at <= (now or utcnow()),
    )
    if activity_id:
        query = query.where(ActivityRow.id == activity_id)
    if prior_id:
        query = query.where(ActivityRow.checkpoint["solitude_draft"]["prior_id"].as_string() == prior_id)
    rows = await db.scalars(query.order_by(ActivityRow.ended_at.desc()).limit(8))
    for row in rows:
        if activity_evidence_kind(row) is not EvidenceKind.observed:
            continue
        proof = row.checkpoint.get("solitude_draft")
        if not isinstance(proof, dict):
            continue
        try:
            digest = local_workshop.derived_digest(settings.data_dir, settings.actor_id, proof["file"])
        except (KeyError, OSError, ValueError):
            continue
        if digest == proof.get("sha256") and (row.attention or {}).get("receipt_ref") == "workshop:" + digest:
            return Original("draft_receipt:" + row.id, digest, {"text": "已保存并逐字核对一份自己的私稿。"})
    return None


def source_types(sources: dict[str, str]) -> list[str]:
    labels = {"observation": "观察", "gap": "独处时段", "work": "本人作品", "slot": "既有活动",
              "persona": "人设", "draft_receipt": "实际作品回执", "association": "可回看的经历",
              "motive_access": "既有牵挂", "private_thought": "独处看法"}
    return sorted({labels[k.partition(":")[0]] for k in sources if k.partition(":")[0] in labels})


def thought_digest(ident: str, kind: str, text: str) -> str:
    return hashlib.sha256(json.dumps([ident, kind, text], ensure_ascii=False).encode()).hexdigest()


async def available(
    db: AsyncSession, settings: Settings, sources: dict[str, str], *, lock: bool = False,
    now: datetime | None = None,
) -> bool | None:
    observation_refs: dict[str, str] = {}
    association_refs: dict[str, str] = {}
    motive_refs: dict[str, str] = {}
    at = now or utcnow()
    thought_policy = None
    for key, digest in sorted(sources.items()):
        kind, _, ident = key.partition(":")
        if kind == "observation":
            observation_refs[key] = digest
            continue
        if kind == "association":
            association_refs[key] = digest
            continue
        if kind == "motive_access":
            motive_refs[key] = digest
            continue
        if kind == "private_thought":
            from ling.infra.solitude import SolitudeReflection
            from ling.kernel.solitude import config

            if thought_policy is None:
                thought_policy = await config(db, settings)
            row = await db.get(SolitudeReflection, ident, populate_existing=True, with_for_update=lock)
            if (not row or row.actor_id != settings.actor_id or not row.text
                    or row.persona_id != thought_policy.persona_id
                    or not at - timedelta(days=thought_policy.memory.max_retention_days) <= row.created_at <= at
                    or thought_digest(row.activity_id, row.kind, row.text) != digest):
                return False
            continue
        if kind == "persona":
            revision = await db.scalar(select(Persona.revision).where(Persona.id == ident))
            if revision is None or str(revision) != digest:
                return False
            continue
        if kind == "work":
            try:
                material = _work(settings, ident)
            except OSError:
                return None
        elif kind == "draft_receipt":
            material = await verified_draft(db, settings, activity_id=ident, now=now)
        elif kind == "slot":
            material = await activity(db, settings, ident, lock=lock)
        elif kind == "gap":
            from ling.kernel import life_boundary

            entry = await life_boundary.origin(db, settings, ident)
            material = gap_original(settings, ident, entry) if entry else None
        else:
            return False
        if not material or material.digest != digest:
            return False
    if motive_refs:
        from ling.kernel.life_motives import provenance_current

        if not await provenance_current(db, settings, motive_refs, now=at, lock=lock):
            return False
    if association_refs:
        from ling.kernel.life_association import current_extra

        if (checked := await current_extra(db, settings, association_refs, now=at, lock=lock)) is not True:
            return checked
    if observation_refs:
        from ling.domains.agenda.observation_sources import observation_dependencies_current

        return await observation_dependencies_current(db, settings, observation_refs, now=at)
    return True
