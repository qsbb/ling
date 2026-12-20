"""Completed work receipts and their private experiences share one transaction."""

import pytest
from sqlalchemy import select

from ling import worker
from ling.domains.memory.self_timeline import SelfTimelineService
from ling.domains.memory.service import remember_completed_activity
from ling.infra.db import session_scope
from ling.infra.models import (
    ActivityRow,
    SelfExperienceRow,
    WorkAttempt,
    WorkEvent,
    WorkRow,
    utcnow,
)
from ling.kernel.work import calls
from tests.integration import test_desktop_tasks as desktop
from tests.integration.test_desktop_tasks import linked as linked
from tests.integration.test_tools_turn_wiring import endpoint as endpoint
from tests.integration.test_work import Model, advance, command, get, post
from tests.integration.test_work_chat_terms import call, turn
from tests.integration.test_work_notepad import queue
from tests.integration.test_work_tools import invoke
from tests.integration.test_work_video import Viewer, enqueue


async def _receipts(db, actor, wid):
    await db.flush()
    events = list(await db.scalars(select(WorkEvent).where(
        WorkEvent.work_id == wid, WorkEvent.activity_id.is_not(None),
    ).order_by(WorkEvent.seq)))
    activities = {
        row.id: row for row in await db.scalars(select(ActivityRow).where(
            ActivityRow.actor_id == actor, ActivityRow.kind == "work",
        )) if f"work:{wid}" in row.source_event_ids
    }
    assert len(events) == len(activities)
    assert {ev.activity_id for ev in events} == activities.keys()
    memories = list(await db.scalars(select(SelfExperienceRow).where(
        SelfExperienceRow.actor_id == actor,
    )))
    # Each test has just one work item. Include unlinked experiences to catch extra writes.
    assert {row.dedupe_key for row in memories} == {f"activity:{key}" for key in activities}
    assert len(memories) == len(events)
    by_key = {row.dedupe_key: row for row in memories}
    result = []
    for ev in events:
        act = activities[ev.activity_id]
        receipt = await db.get_one(WorkAttempt, act.attention["receipt_ref"])
        assert receipt.work_id == wid and act.state == "completed"
        if ev.kind == "check":
            assert receipt.runner == "self" and receipt.state == "accepted"
        else:
            assert receipt.id == (ev.data.get("target") or ev.data["attempt"])
        assert act.source_event_ids == [f"work:{wid}"]
        memory = by_key[f"activity:{act.id}"]
        assert memory.origin == act.origin == "tool_receipt"
        assert memory.visibility == act.visibility == "actor_private"
        assert memory.source_event_ids == [f"activity:{act.id}", "evidence:observed"]
        assert memory.occurred_at == act.ended_at
        assert act.attention["last_operation"] in memory.summary
        result.append((ev.kind, act.id, memory.id, memory.summary))
    timeline = SelfTimelineService(db, actor_id=actor)
    assert not {entry.experience_id for entry in await timeline.recent()} & {row.id for row in memories}
    return result


async def test_each_real_step_keeps_its_own_history_after_cancel(logged_in):
    e = logged_in
    actor = e.settings.actor_id
    wid = (await post(e, {"objective": "整理手记"}))["id"]
    private = "旧船票夹在蓝布本里"
    assert await advance(e.settings, Model({"action": "write", "text": private}))
    ref = (await get(e, wid))["latest"]
    assert await advance(e.settings, Model({"action": "check", "ref": ref, "text": "旧船票"}))
    assert await advance(e.settings, Model(invoke("clock.now", tz="Invalid/Region")))
    assert await advance(e.settings, Model())
    assert any(a["state"] == "failed" for a in (await get(e, wid))["attempts"])
    async with session_scope() as db:
        before = await _receipts(db, actor, wid)
        assert [r[0] for r in before] == ["artifact", "check"]
        assert private not in str(before)
        for _, activity_id, _, _ in before:
            assert await remember_completed_activity(db, actor_id=actor, activity_id=activity_id)
    await command(e, wid, "cancel")
    assert (await get(e, wid))["state"] == "cancelled"
    assert (await get(e, wid, f"/artifacts/{ref}"))["body"] == private
    async with session_scope() as db:
        assert await _receipts(db, actor, wid) == before
    await command(e, wid, "forget")
    await get(e, wid, f"/artifacts/{ref}", 404)
    async with session_scope() as db:
        for _, activity_id, _, _ in before:
            assert not await remember_completed_activity(db, actor_id=actor, activity_id=activity_id)
        assert not await SelfTimelineService(db, actor_id=actor).recent()


async def test_tool_memory_failure_rolls_back_the_receipt_and_retries_once(logged_in, monkeypatch):
    e = logged_in
    actor = e.settings.actor_id
    wid = (await post(e, {"objective": "核对时间"}))["id"]
    assert await advance(e.settings, Model(invoke("clock.now", tz="Asia/Tokyo")))
    aid = next(a["id"] for a in (await get(e, wid))["attempts"] if a["runner"] == "tool")
    at = utcnow()

    async def receive():
        async with session_scope() as db:
            w = await db.get_one(WorkRow, wid, with_for_update=True)
            a = await db.get_one(WorkAttempt, aid)
            await calls.settle(db, w, a, at, "succeeded", {"observed_at": at.isoformat()})

    record = SelfTimelineService.record_completed_activity

    async def fail_after_write(timeline, activity_id):
        assert await record(timeline, activity_id)
        async with session_scope() as other:
            assert await _receipts(other, actor, wid) == []
        raise RuntimeError("rollback work and experience")

    with monkeypatch.context() as patch:
        patch.setattr(SelfTimelineService, "record_completed_activity", fail_after_write)
        with pytest.raises(RuntimeError, match="rollback work and experience"):
            await receive()
    async with session_scope() as db:
        assert await _receipts(db, actor, wid) == []
        assert (await db.get_one(WorkAttempt, aid)).state == "prepared"
    await receive()
    async with session_scope() as db:
        before = await _receipts(db, actor, wid)
        assert [r[0] for r in before] == ["tool_result"]
        assert (await db.get_one(WorkAttempt, aid)).state == "succeeded"
    await receive()
    async with session_scope() as db:
        assert await _receipts(db, actor, wid) == before


@pytest.mark.parametrize("action", ["cancel", "revise", "forget"])
async def test_video_ready_before_control_is_counted_only_if_retained(logged_in, monkeypatch, action):
    e = logged_in
    viewer = Viewer()
    _, _, wid, _, payload = await enqueue(e, monkeypatch, viewer)
    await worker.handle_media_video_read(payload)
    assert len(viewer.calls) == 1
    await command(e, wid, action, **({"text": "保留已有观察"} if action == "revise" else {}))
    async with session_scope() as db:
        items = await _receipts(db, e.settings.actor_id, wid)
        assert [r[0] for r in items] == ([] if action == "forget" else ["tool_result"])
        if items:
            assert "已取得所选视频的描述" in items[0][-1]


async def test_chat_cancellation_retains_the_previous_verified_read(logged_in, endpoint, monkeypatch):
    e = logged_in
    win, _, wid, aid, payload = await enqueue(e, monkeypatch, Viewer())
    await worker.handle_media_video_read(payload)
    assert (await get(e, wid))["state"] != "cancelled"
    async with session_scope() as db:
        assert (await db.get_one(WorkAttempt, aid)).state == "waiting_job"
        assert await _receipts(db, e.settings.actor_id, wid) == []
    await turn(e, endpoint, win, "这个先取消吧", call(0, "cancel", id=wid))
    assert (await get(e, wid))["state"] == "cancelled"
    async with session_scope() as db:
        items = await _receipts(db, e.settings.actor_id, wid)
        assert [r[0] for r in items] == ["tool_result"]
        assert (await db.get_one(WorkAttempt, aid)).state == "succeeded"


async def test_verified_desktop_result_before_pause_has_an_experience(logged_in, linked):
    e = logged_in
    _, companion = linked
    wid, _ = await queue(e)
    await desktop.DesktopCompanion(companion, desktop.TestEditor()).tick()
    await command(e, wid, "pause")
    async with session_scope() as db:
        items = await _receipts(db, e.settings.actor_id, wid)
        assert [r[0] for r in items] == ["artifact", "tool_result"]
        assert "记事本" in items[-1][-1]
