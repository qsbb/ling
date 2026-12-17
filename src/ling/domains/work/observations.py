"""A real activity has one receipt. A repeated observation need not be new progress."""

from ling.domains.activity.service import ActivityService
from ling.domains.memory.self_timeline import SelfTimelineService
from ling.domains.work.service import digest, record, update_progress


async def experience(db, w, a, now, label, ev):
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
        foreground=not a.package.get("domain"),
        last_operation=label,
    )
    await activity.transition(item.activity_id, "completed", completion_evidence=label, now=now)
    ev.activity_id = item.activity_id
    await SelfTimelineService(db, actor_id=w.actor_id).record_completed_activity(item.activity_id)


def observe(w, obs, *, progress=True, basis=None):
    seen = w.progress.get("seen", [])
    fp = digest(obs if basis is None else basis)
    stalled = 0 if progress and fp not in seen else w.progress.get("stalled", 0) + 1
    update_progress(w, observation=obs, seen=[*seen[-15:], fp], stalled=stalled)
    if stalled >= 2:
        w.state = "review"
        w.wake_at = None


async def received(db, w, a, now, state, receipt=None):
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
            "desktop.write": "已通过记事本回读核对写入内容",
            "clock.now": "已查阅时间",
            "work.inspect": "已核对稿件",
        }.get(p["tool"], "已收到外部工具的查询结果")
        await experience(db, w, a, now, label, ev)
