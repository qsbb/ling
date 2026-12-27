"""Move a decision, not its last result. An external attempt is never replayed here."""

from __future__ import annotations

from datetime import datetime, timedelta

from sqlalchemy import select

from ling.domains.activity.service import ActivityService, InvalidTransition
from ling.domains.intent.service import DEFAULT_TTL_HOURS
from ling.infra.models import ActivityCompletionNotice as Notice
from ling.infra.models import (
    ActivityRow,
    DesktopTaskRow,
    IntentRow,
    OutboxEvent,
    ProactiveOpportunity,
)


async def work_row(db, actor, activity_id):
    row = await db.get(ActivityRow, activity_id, with_for_update=True, populate_existing=True)
    if row is None or row.actor_id != actor or not row.intent_id:
        raise KeyError("没有这项独立活动")
    return row


def enqueue(db, row, due):
    rev = row.checkpoint["step"]
    db.add(
        OutboxEvent(
            id=f"step_{row.id}_{rev}",
            topic="activity.intent.step",
            available_at=due,
            payload={"activity_id": row.id, "step": rev},
        )
    )


async def pause_stranded_activities(db, *, actor: str, now: datetime) -> None:
    """A completed decision with no successor is not ongoing work.

    Only plain, self-directed checkpoints are eligible. Device jobs, external
    callbacks and work waiting for confirmation keep their own lifecycle.
    Never replay an action or infer a completion from elapsed time.
    """
    from ling.kernel import video_sessions

    await video_sessions.recover(db, actor, now)
    service = ActivityService(db, actor_id=actor)
    finished = await db.execute(
        select(ActivityRow, OutboxEvent.payload)
        .join(IntentRow, IntentRow.id == ActivityRow.intent_id)
        .join(OutboxEvent, OutboxEvent.id == "step_" + ActivityRow.id + "_" + ActivityRow.checkpoint["step"].as_string())
        .where(
            ActivityRow.actor_id == actor, ActivityRow.state == "running",
            ActivityRow.kind == "independent", ActivityRow.origin == "model_inference",
            ActivityRow.visibility == "actor_private",
            IntentRow.actor_id == actor, IntentRow.source_kind == "self", IntentRow.kind == "act",
            IntentRow.state == "handed_off", IntentRow.handoff_ref == "activity:" + ActivityRow.id,
            IntentRow.visibility == "actor_private",
            IntentRow.window_id.is_(None), IntentRow.subject_id.is_(None),
            OutboxEvent.topic == "activity.intent.step", OutboxEvent.state == "done",
            OutboxEvent.processed_at.is_not(None), OutboxEvent.available_at <= now,
        )
        .with_for_update(of=ActivityRow, skip_locked=True)
        .execution_options(populate_existing=True)
    )
    for row, payload in finished:
        cp = row.checkpoint
        if (
            not isinstance(cp, dict) or not isinstance(payload, dict)
            or set(cp) - {"goal", "step", "not_before", "observation"}
            or type(cp.get("step")) is not int or cp["step"] < 1 or type(payload.get("step")) is not int
            or payload.get("activity_id") != row.id or payload.get("step") != cp["step"]
        ):
            continue
        try:
            if not ready(row, now):
                continue
        except (ValueError, TypeError):
            continue
        observation = cp.get("observation")
        if observation is not None and not (isinstance(observation, dict) and observation.get("tool") == "search"):
            continue
        await service.transition(row.id, "paused", checkpoint={**cp, "outcome": "decision_unavailable"}, now=now)


async def move_work(db, row, *, now, due=None, cancel=False):
    cp = dict(row.checkpoint)
    if cancel and row.state == "cancelled":
        return
    if row.state not in {"proposed", "paused", "running"}:
        raise InvalidTransition("活动已结束或设备正在执行；不能把已执行的部分改回未执行")
    if "video_session" in cp:
        from ling.kernel import video_sessions

        if cancel:
            await video_sessions.end(db, row, now, "你结束了本轮", cancelled=True)
            return
        raise InvalidTransition("请在视频应用里暂停或继续这轮浏览")
    svc = ActivityService(db, actor_id=row.actor_id)
    if cp.get("computer_pending"):
        from ling.kernel import activity_computer

        await activity_computer.move(db, row, now=now, due=due, cancel=cancel)
        return
    if task_id := cp.get("desktop_task_id"):
        from ling.domains.desktop.service import QUEUE_TTL, finish

        task = await db.get(DesktopTaskRow, (row.actor_id, task_id), with_for_update=True)
        if not task or task.intent_id != row.intent_id or task.state not in {"running", "queued"}:
            raise InvalidTransition("原设备未确认有可更改的任务")
        if cancel:
            running = task.state == "running"
            finish(task, "interrupted" if running else "cancelled", "owner_cancelled", now)
            await svc.transition(
                row.id,
                "cancelled",
                checkpoint={
                    **cp,
                    "outcome": "stopped_after_handoff" if running else "cancelled",
                    "last_device_step": task.step,
                },
                now=now,
            )
            return
        if (
            task.state != "queued"
            or now >= task.expires_at
            or due is None
            or not task.authorized_until
            or max(now, due) >= task.authorized_until
        ):
            raise InvalidTransition("设备已领取或超过原授权，不能改期重发")
        cp["not_before"] = due.isoformat()
        row.checkpoint = cp
        task.expires_at = min(task.authorized_until, max(now, due) + QUEUE_TTL)
        return
    if cancel:
        await svc.transition(
            row.id, "cancelled", checkpoint={**cp, "outcome": "cancelled"}, now=now
        )
        return
    if due is None or due.tzinfo is None:
        raise InvalidTransition("改期需要明确的时间和时区")
    intent = await db.get(IntentRow, row.intent_id)
    if not intent or (
        intent.explicit_deadline and intent.expires_at and max(now, due) >= intent.expires_at
    ):
        raise InvalidTransition("不能超过原约定的截止时间")
    if cp.get("not_before") == due.isoformat():
        return
    cp.update(step=int(cp["step"]) + 1, not_before=due.isoformat())
    cp.pop("device_challenge", None)
    if cp.get("device_readback"):
        cp["await_device"] = True
    if row.state == "paused":
        # Scheduling a review doesn't mean a device has resumed.
        cp["resume_scheduled"] = True
    row.checkpoint = cp
    enqueue(db, row, due)


async def move_notice(db, row, notice_id, *, now, due=None, cancel=False):
    notice = await db.get(Notice, notice_id, with_for_update=True, populate_existing=True)
    if not notice or notice.activity_id != row.id:
        raise KeyError("没有这项活动的通知承诺")
    if notice.cancelled_at:
        if cancel:
            return notice
        raise InvalidTransition("通知已取消")
    intent = await db.scalar(
        select(IntentRow)
        .where(
            IntentRow.actor_id == row.actor_id,
            IntentRow.source_kind == "activity",
            IntentRow.source_ref == f"notice:{notice.id}",
            IntentRow.kind == "reach_out",
        )
        .with_for_update()
    )
    if intent is not None:
        opportunity = await db.scalar(
            select(ProactiveOpportunity)
            .where(
                ProactiveOpportunity.actor_id == row.actor_id,
                ProactiveOpportunity.source_event_id == f"intent:{intent.id}",
            )
            .with_for_update()
        )
        if opportunity is not None and (
            opportunity.state not in {"candidate", "bound_candidate"}
            or opportunity.sent_at
            or opportunity.delivery_operation_id
            or opportunity.delivery_state
        ):
            raise InvalidTransition("通知已处理或正在投递；不能撤销或重新发送")
        if intent.state not in {"open", "handed_off"}:
            raise InvalidTransition("通知已结束")
        if cancel:
            if intent.state == "open":
                intent.state = "dropped"
            if opportunity is not None:
                opportunity.state, opportunity.rejected_reason = "rejected", "notice_cancelled"
        else:
            end = max(now, due) + timedelta(hours=DEFAULT_TTL_HOURS)
            intent.not_before, intent.expires_at = due, end
            if opportunity is not None:
                opportunity.not_before, opportunity.expires_at, opportunity.best_until = (
                    due,
                    end,
                    end,
                )
    notice.amended_at = now
    if cancel:
        notice.cancelled_at = now
    else:
        notice.not_before = due
    return notice


async def reassess(db, row, now):
    """An explicit fresh decision is not a resume from obsolete evidence."""
    from ling.domains.activity_sources import source_current

    cp = dict(row.checkpoint)
    if (
        row.state != "paused"
        or cp.get("outcome") != "source_changed"
        or cp.get("await_device")
        or cp.get("desktop_task_id")
        or cp.get("computer_pending")
        or cp.get("device_readback")
        or not await source_current(db, row)
    ):
        raise InvalidTransition("只有来源仍可用、未交给设备的失效断点可以重新查看")
    intent = await db.get(IntentRow, row.intent_id)
    if not intent or (intent.explicit_deadline and intent.expires_at and now >= intent.expires_at):
        raise InvalidTransition("原约定已过期")
    previous = cp.pop("observation", {}) or {}
    cp.update(
        last_checked={k: previous[k] for k in ("tool", "file", "sha256") if k in previous},
        step=cp["step"] + 1,
        resume_scheduled=True,
        outcome="requested_fresh_observation",
    )
    cp.pop("not_before", None)
    row.checkpoint = cp
    enqueue(db, row, now)


def ready(row, now):
    cp = row.checkpoint
    if cp.get("computer_pending") or cp.get("await_device") or (row.state == "paused" and not cp.get("resume_scheduled")):
        return False
    raw = cp.get("not_before")
    return not raw or datetime.fromisoformat(raw) <= now


async def reread(session, settings, row, search):
    """Only present saved observations after checking their original authority again."""
    proof = row.checkpoint.get("device_readback")
    if proof:
        from ling.infra.models import DesktopDeviceRow
        from ling.kernel.activity_device_review import pairing

        device = await session.get(DesktopDeviceRow, row.actor_id, populate_existing=True)
        if not device or not device.token_hash or device.paused or proof["pair"] != pairing(device):
            return False
    obs = row.checkpoint.get("observation")
    if not obs:
        return True
    if not isinstance(obs, dict):
        return False
    if obs.get("tool") == "computer_use":
        from ling.kernel.activity_computer import witnessed as computer_witnessed

        return await computer_witnessed(session, settings, row, obs)
    if obs.get("tool") == "universal":
        from ling.universal.activity import witnessed

        return await witnessed(session, settings, row, obs)
    if "operation_id" in obs:
        from ling.kernel.channel_actions import activity_receipt

        current = await activity_receipt(session, settings, row, obs)
        return current is not None and current == obs
    if obs.get("tool") == "search" and isinstance(obs.get("query"), str):
        return await search(session, obs["query"]) == obs
    if obs.get("tool") == "web.search":
        from ling.kernel import activity_search

        return await activity_search.reread(session, settings, row, obs)
    if obs.get("tool") == "creative_draft":
        from ling.kernel import activity_creative

        drafts = await activity_creative.lookup(session, settings.actor_id, activity_creative.PREFIX + row.id)
        return bool(drafts and obs == activity_creative.observation(drafts[0][0]))
    if obs.get("tool") == "workshop" and row.visibility == "actor_private":
        from ling.domains.desktop import local_workshop

        try:
            if "inspiration" in row.checkpoint and obs.get("derived"):
                return local_workshop.derived_digest(settings.data_dir, row.actor_id, obs["file"]) == obs.get("sha256")
            actual = local_workshop.read_work(settings.data_dir, row.actor_id, obs["file"])
            return bool(actual.get("sha256")) and actual["sha256"] == obs.get("sha256")
        except (OSError, ValueError, KeyError):
            return False
    return False


async def review(db, settings, row, search, now):
    if await reread(db, settings, row, search):
        return True
    # The premise has changed. Keep the old receipt for audit, not as current model input.
    cp = dict(row.checkpoint)
    cp.pop("resume_scheduled", None)
    cp["outcome"] = "source_changed"
    if row.state == "running":
        await ActivityService(db, actor_id=row.actor_id).transition(
            row.id, "paused", checkpoint=cp, now=now
        )
    elif row.state == "paused":
        row.checkpoint = cp
    return False


async def may_claim_desktop(db, task, now):
    if not task.intent_id:
        return True
    row = await db.scalar(
        select(ActivityRow).where(
            ActivityRow.actor_id == task.actor_id, ActivityRow.intent_id == task.intent_id
        )
    )
    if not row or row.state != "running" or row.checkpoint.get("desktop_task_id") != task.id:
        return False
    if not ready(row, now):
        return False
    from ling.domains.activity_sources import source_current

    return await source_current(db, row)
