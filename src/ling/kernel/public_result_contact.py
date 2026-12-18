"""A verified public own result can independently give a familiar contact something to say."""

from __future__ import annotations

import hashlib
import json
from dataclasses import dataclass
from datetime import datetime, timedelta

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from ling.domains.agenda.original_expression import PUBLIC_RESULT, public_result_need
from ling.domains.evidence import EvidenceKind, activity_evidence_kind
from ling.domains.memory.self_timeline import SelfTimelineService
from ling.infra.models import ActivityRow, LiveSessionRow, Operation, SelfExperienceRow

PUBLIC_RESULT_AGE = timedelta(hours=16)


@dataclass(frozen=True)
class PublicResult:
    reference: str
    text: str
    expires_at: datetime


async def _verified_result(
    db: AsyncSession, actor: str, experience: SelfExperienceRow, activity: ActivityRow, now: datetime,
    *, lock: bool,
) -> PublicResult | None:
    # One actually public producer: a user-authorized host broadcast with
    # both a witnessed start and confirmed stage/platform shutdown.
    receipt = (activity.checkpoint or {}).get("live_public_result")
    if (
        not isinstance(receipt, dict) or not all(isinstance(receipt.get(key), str) for key in (
            "run", "start", "stop", "observed_at",
        )) or activity.origin != "tool_receipt" or activity.kind != "livestream"
        or activity_evidence_kind(activity) is not EvidenceKind.observed
        or activity.intent_id or activity.plan_id or activity.schedule_segment_id
        or activity.source_event_ids != [receipt["run"]]
        or not activity.ended_at or not now - PUBLIC_RESULT_AGE < activity.ended_at <= now
        or activity.ended_at.isoformat() != receipt["observed_at"]
    ):
        return None
    lock_mode = {"read": True} if lock else None
    run = await db.get(LiveSessionRow, receipt["run"], populate_existing=True, with_for_update=lock_mode)
    if not run or run.actor_id != actor or run.state != "ended":
        return None
    meta = run.runtime or {}
    if not (
        meta.get("mode") == "broadcast" and meta.get("role", "host") == "host"
        and meta.get("confirmed_live_at") and meta.get("stop_output_confirmed") is True
        and meta.get("stop_platform_confirmed") is True
    ):
        return None
    for verb in ("start", "stop"):
        event = await db.get(Operation, receipt[verb], populate_existing=True, with_for_update=lock_mode)
        if (
            not event or event.actor_id != actor or event.kind != f"livestream.{verb}" or event.state != "succeeded"
            or event.payload.get("session_id") != run.id or event.payload.get("connector_id") != run.connector_id
            or event.payload.get("room_id") != run.room_id
        ):
            return None
    # Never project stream topics, comment text, creator audience data, or
    # the stage transcript. Only the actor's verified public result.
    sealed = json.dumps([
        experience.id, experience.summary, activity.id, activity.completion_evidence,
        activity.ended_at.isoformat(), receipt, meta.get("confirmed_live_at"), meta.get("platform_observed_at"),
    ], ensure_ascii=False, sort_keys=True)
    digest = hashlib.sha256(sealed.encode()).hexdigest()
    return PublicResult(
        f"{PUBLIC_RESULT}{experience.id}:{digest}", "我完成了一场公开直播，舞台和平台均已确认结束。",
        activity.ended_at + PUBLIC_RESULT_AGE,
    )


async def public_result(
    db: AsyncSession, actor: str, now: datetime, *, reference: str | None = None, lock: bool = False,
) -> PublicResult | None:
    experience_id = None
    if reference is not None:
        if not public_result_need(reference):
            return None
        experience_id = reference.removeprefix(PUBLIC_RESULT).partition(":")[0]
    shelf = SelfTimelineService(db, actor_id=actor)
    if lock and experience_id:
        experience = await db.get(
            SelfExperienceRow, experience_id, populate_existing=True, with_for_update={"read": True},
        )
        if not experience or not experience.dedupe_key.startswith("activity:"):
            return None
        activity_id = experience.dedupe_key.removeprefix("activity:")
        # Acquire before revalidating the original dual-public, exact lineage.
        await db.scalar(select(ActivityRow.id).where(ActivityRow.id == activity_id).with_for_update(read=True))
        await db.get(ActivityRow, activity_id, populate_existing=True)
    records = await shelf.library_records(
        allow_actor_private=False, since=now - PUBLIC_RESULT_AGE, experience_id=experience_id, limit=4,
    )
    for experience, activity in records:
        result = await _verified_result(db, actor, experience, activity, now, lock=lock)
        if result is not None and (reference is None or result.reference == reference):
            return result
    return None
