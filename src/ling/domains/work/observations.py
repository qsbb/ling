"""A real activity has one receipt. A repeated observation need not be new progress."""

from sqlalchemy import select

from ling.domains.activity.service import ActivityService
from ling.domains.memory.service import remember_completed_activity
from ling.domains.presence.service import resting_now
from ling.domains.work.service import artifact, digest, progress_view, record, update_progress
from ling.infra.models import WorkAttempt, WorkEvent
from ling.ports.tool_ids import CLOCK_NOW_TOOL_ID


async def complete_activity(db, w, a, now, label, ev) -> str:
    activity = ActivityService(db, actor_id=w.actor_id)
    # Keep private materials in the work projection, never in a global activity title.
    item = await activity.propose(
        kind="work",
        origin="tool_receipt",
        visibility="actor_private",
        source_event_ids=["work:" + w.id],
    )
    await activity.transition(item.activity_id, "running", now=a.created_at)
    await activity.observe(
        item.activity_id,
        receipt_ref=a.id,
        at=now,
        foreground=not a.package.get("domain") and not await resting_now(db, w.actor_id, now),
        last_operation=label,
    )
    await activity.transition(item.activity_id, "completed", completion_evidence=label, now=now)
    ev.activity_id = item.activity_id
    return item.activity_id


async def observed_drafts(db, w, events):
    """Check one batch without copying any activity state into work."""
    activity = ActivityService(db, actor_id=w.actor_id)
    receipts = await activity.completed_receipts(
        {ev.activity_id for ev in events if ev.activity_id}, kind="work", source="work:" + w.id
    )
    return {
        ev.seq
        for ev in events
        if ev.activity_id in receipts
        and ("attempt" not in ev.data or ev.data["attempt"] == receipts[ev.activity_id])
    }


def observe(w, obs, *, progress=True, basis=None):
    seen = w.progress.get("seen", [])
    fp = digest(obs if basis is None else basis)
    stalled = 0 if progress and fp not in seen else w.progress.get("stalled", 0) + 1
    update_progress(w, observation=obs, seen=[*seen[-15:], fp], stalled=stalled)
    if stalled >= 2:
        w.state = "review"
        w.wake_at = None


async def record_tool_result(db, w, a, now, state, receipt=None) -> str | None:
    """Record one actual tool result even if control reached us before the next poll."""
    a.state = state
    p = a.package
    a.receipt = {
        "call": a.id,
        "tool": p["tool"],
        "outcome": state,
        "refs": p["refs"],
        **(receipt or {}),
    }
    kind = "tool_blocked" if state in {"denied", "budget"} else "tool_result"
    ev = record(db, w, kind, {"target": a.id, "state": state, "digest": digest(a.receipt)})
    if state == "succeeded":
        label = {
            "media.watch_video": "已取得所选视频的描述",
            "desktop.write": "已通过记事本回读核对写入内容",
            "clock.now": "已查阅时间",
            "work.inspect": "已核对稿件",
        }.get(p["tool"], "已收到外部工具的查询结果")
        return await complete_activity(db, w, a, now, label, ev)
    return None


async def received(db, w, a, now, state, receipt=None):
    """Settle a verified job when a control command arrives before the next poll."""
    activity_id = await record_tool_result(db, w, a, now, state, receipt)
    if activity_id is not None:
        await remember_completed_activity(db, actor_id=w.actor_id, activity_id=activity_id)


async def material(db, w, refs):
    contents = {}
    for key in refs:
        ev = await artifact(db, w, key)
        if not ev:
            return None
        contents[key] = ev.data["body"]
    return contents


async def _last_activity(db, w):
    """Summarize actual activity, even when a wait or failed attempt was more recent."""
    event = await db.scalar(
        select(WorkEvent)
        .where(
            WorkEvent.work_id == w.id,
            WorkEvent.revision == w.revision,
            WorkEvent.activity_id.is_not(None),
            WorkEvent.kind.in_(("artifact", "read", "check", "tool_result")),
        )
        .order_by(WorkEvent.seq.desc())
        .limit(1)
    )
    if not event:
        return {}
    data = event.data
    if event.kind == "artifact":
        return {"saved": event.seq} if await artifact(db, w, event.seq) else {}
    if event.kind in {"read", "check"}:
        draft = await artifact(db, w, data["ref"], historical=data.get("from_cycle", False))
        if not draft or draft.data["digest"] != data["digest"]:
            return {}
        return {k: data[k] for k in ("ref", "match", "from_cycle") if k in data}
    call = await db.get(WorkAttempt, data["target"])
    if (
        not call
        or (call.work_id, call.revision, call.runner, call.state)
        != (w.id, w.revision, "tool", "succeeded")
        or call.package.get("superseded")
        or call.package.get("effect")
        or data["digest"] != digest(call.receipt)
        or call.receipt.get("call") != call.id
        or call.receipt.get("outcome") != "succeeded"
    ):
        return {}
    tool = call.receipt["tool"]
    if tool == CLOCK_NOW_TOOL_ID:
        return {"tool": tool, "observed_at": call.receipt.get("observed_at")}
    if tool != "work.inspect":
        return {}
    refs = call.receipt["refs"]
    drafts = await material(db, w, refs)
    if drafts is None or digest(drafts) != call.package.get("input_digest"):
        return {}
    result = {"tool": tool, "refs": refs}
    if len(refs) == 2:
        result["逐行内容相同"] = drafts[refs[0]].splitlines() == drafts[refs[1]].splitlines()
    return result


async def life_summary(db, w, *, show_results=True):
    p = await progress_view(db, w) if show_results else {}
    latest = await artifact(db, w, p.get("latest"))
    return {
        "id": w.id,
        "objective": w.objective,
        "state": w.state,
        "现存稿号": latest.seq if latest else None,
        "上次观察": await _last_activity(db, w) if show_results else {},
        "便笺": p.get("note"),
    }
