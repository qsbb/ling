"""Private work made during a self-chosen activity. Draft and step commit together."""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from ling.capabilities.creative_actions import CreativeDraft
from ling.infra.models import ActivityRow, DayPlanRow, IntentRow, ScheduleSegmentRow

ACTION = "creative_draft"
PREFIX = "life_"


@dataclass(frozen=True)
class Slot:
    segment: ScheduleSegmentRow
    plan: DayPlanRow


async def own_slot(
    db: AsyncSession, actor: str, key: str, *, for_contact: bool = False,
) -> Slot | None:
    """Accept only a direct outline or its structural refinements, never borrowed events."""
    current = leaf = await db.get(ScheduleSegmentRow, key, populate_existing=True)
    if not leaf:
        return None
    plan = await db.get(DayPlanRow, leaf.plan_id, populate_existing=True)
    if not plan or plan.actor_id != actor or plan.state not in {"ready", "degraded"}:
        return None
    # block -> hour -> minute. An unexpected reference or broken parent fails closed.
    for _ in range(3):
        if (
            not current or current.actor_id != actor or current.plan_id != plan.id
            or current.status != "current" or current.revision_ended is not None
            or current.anchor_kind or current.intention_id or current.preparation_for_day
            or current.source not in {"model", "rule", "baseline"}
            or current.commitment_level != "tentative"
            or current.visibility not in ({None, "public"} if for_contact else {None, "actor_private", "public"})
            or current.revision_created > plan.revision
            or not (current.start_at <= leaf.start_at < leaf.end_at <= current.end_at)
        ):
            return None
        if not current.parent_id:
            if current.layer == "block" and current.source_event_ids == []:
                return Slot(leaf, plan)
            return None
        if current.source_event_ids != [f"refine:{current.parent_id}"]:
            return None
        current = await db.get(ScheduleSegmentRow, current.parent_id, populate_existing=True)
    return None


async def can_recount(db: AsyncSession, activity: ActivityRow) -> bool:
    """A completed outing may inform a matching private contact, never grant the plan itself."""
    if activity.plan_id or activity.intent_id:
        return False
    if not activity.schedule_segment_id:
        return activity.source_event_ids == []
    slot = await own_slot(db, activity.actor_id, activity.schedule_segment_id, for_contact=True)
    if not slot:
        return False
    from ling.domains.evidence_kinds import (
        SCHEDULE_STEP,
        schedule_choice,
        schedule_outcome,
        schedule_sources,
    )

    if schedule_outcome(activity) != "simulated" or schedule_choice(activity) != "simulate":
        return False
    segment = slot.segment
    refs = [f"schedule_segment:{segment.id}", f"plan:{slot.plan.id}", "schedule_choice:simulate"]
    parent = segment.id
    for key in schedule_sources(activity)[1:]:
        step = await own_slot(db, activity.actor_id, key, for_contact=True)
        if not step or step.segment.parent_id != parent:
            return False
        refs.append(SCHEDULE_STEP + key)
        parent = key
    # Ordinary outlines have no visibility override. Require the worker's exact
    # binding and observed place before relying on the activity's own audience.
    return (
        activity.source_event_ids == refs
        and activity.place_id == segment.place_id
        and activity.simulation_action == segment.title
        and activity.simulation_observed_at is not None
        and segment.start_at <= activity.simulation_observed_at < segment.end_at
        and activity.ended_at == segment.end_at
    )


async def source_slot(db: AsyncSession, row: ActivityRow, intent: IntentRow | None) -> Slot | None:
    from ling.domains.activity_sources import source_current

    if (
        not intent or intent.id != row.intent_id or row.actor_id != intent.actor_id
        or intent.window_id or intent.subject_id or intent.source_kind != "self"
        or intent.kind != "act" or row.visibility != "actor_private" or intent.visibility != "actor_private"
        or intent.source_ref is None or not intent.source_ref.startswith("segment:")
        or row.source_event_ids != [f"intent:{intent.id}", intent.source_ref]
        or not await source_current(db, row)
    ):
        return None
    return await own_slot(db, row.actor_id, intent.source_ref.removeprefix("segment:"))


def make_draft(row: ActivityRow, choice: dict, now: datetime) -> CreativeDraft | None:
    # The text-only model adapter must satisfy the same contract as native tools.
    if set(choice) != {"action", "kind", "caption", "image_prompt"}:
        return None
    kind, caption, prompt = choice["kind"], choice["caption"], choice["image_prompt"]
    if (
        kind not in ("photo_share", "creative_sketch")
        or not isinstance(caption, str) or not caption.strip() or len(caption) > 1000
        or not isinstance(prompt, str) or not prompt.strip() or len(prompt) > 2000
    ):
        return None
    return CreativeDraft(
        draft_id=PREFIX + row.id, kind=kind, caption=caption.strip(),
        image_prompt=prompt.strip(), created_at=now.isoformat(),
    )


def observation(draft: CreativeDraft) -> dict:
    label = "模拟拍照" if draft.kind == "photo_share" else "画作"
    return {"tool": ACTION, "draft_id": draft.draft_id, "summary": f"已保存{label}草稿，未生图、未发送"}


async def lookup(
    db: AsyncSession, actor: str, draft_id: str | None = None,
) -> list[tuple[CreativeDraft, Slot]]:
    """Read the committed checkpoint and its original audience, never infer by time or title."""
    query = select(ActivityRow, IntentRow).join(IntentRow, IntentRow.id == ActivityRow.intent_id).where(
        ActivityRow.actor_id == actor, ActivityRow.kind == "independent",
        ActivityRow.visibility == "actor_private",
        ActivityRow.checkpoint[ACTION].as_string().is_not(None),
    )
    if draft_id is not None:
        if not draft_id.startswith(PREFIX):
            return []
        query = query.where(ActivityRow.id == draft_id.removeprefix(PREFIX))
    result = []
    for row, intent in await db.execute(query.execution_options(populate_existing=True)):
        raw = row.checkpoint[ACTION]
        if not isinstance(raw, dict) or raw.get("draft_id") != PREFIX + row.id:
            continue
        if slot := await source_slot(db, row, intent):
            result.append((CreativeDraft.from_dict(raw), slot))
    return result
