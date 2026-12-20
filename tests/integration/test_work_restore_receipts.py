"""Restore checks only completed, still-authorized receipts before stopping the queue."""

import pytest

from ling import worker
from ling.domains.memory.self_timeline import SelfTimelineService
from ling.infra.db import session_scope
from ling.infra.models import MediaEvidenceRow, WorkAttempt, WorkRow
from ling.kernel.work.restore import quarantine
from tests.integration import test_desktop_tasks as desktop
from tests.integration.test_desktop_tasks import linked as linked
from tests.integration.test_work import get
from tests.integration.test_work_activity_memory import _receipts
from tests.integration.test_work_notepad import queue
from tests.integration.test_work_video import Viewer, enqueue


@pytest.mark.parametrize("state", ["queued", "successful", "superseded", "forgotten", "cancelled"])
async def test_restored_video_uses_verified_results_only(logged_in, monkeypatch, state):
    e = logged_in
    actor = e.settings.actor_id
    _, evidence, wid, _, payload = await enqueue(e, monkeypatch, Viewer())
    if state != "queued":
        await worker.handle_media_video_read(payload)
    if state == "superseded":
        async with session_scope() as db:
            (await db.get_one(MediaEvidenceRow, evidence)).media_ref = "file:other.mp4"
    markers = {}
    if state in {"forgotten", "cancelled"}:
        markers[wid] = {"actor": actor, "revision": 1, "state": state}
    async with session_scope() as db:
        await quarantine(db, markers)
        before = await _receipts(db, actor, wid)
        assert [r[0] for r in before] == (["tool_result"] if state in {"successful", "cancelled"} else [])
    async with session_scope() as db:
        w = await db.get_one(WorkRow, wid)
        assert w.state == (state if markers else "paused")
        await quarantine(db, markers)
        assert await _receipts(db, actor, wid) == before


async def test_restore_rolls_back_incomplete_input_and_failed_observation(logged_in, linked, monkeypatch):
    e = logged_in
    actor = e.settings.actor_id
    wid, aid = await queue(e)
    await desktop.DesktopCompanion(linked[1], desktop.TestEditor()).tick()
    first = await get(e, wid)
    async with session_scope() as db:
        previous = await _receipts(db, actor, wid)
        assert [r[0] for r in previous] == ["artifact"]
    with pytest.raises(KeyError):
        async with session_scope() as db:
            await quarantine(db, {wid: {"actor": actor, "state": "cancelled"}})
    assert (await get(e, wid))["version"] == first["version"]

    record = SelfTimelineService.record_completed_activity

    async def abort(timeline, activity_id):
        assert await record(timeline, activity_id)
        raise RuntimeError("abort verified restore")

    with monkeypatch.context() as patch:
        patch.setattr(SelfTimelineService, "record_completed_activity", abort)
        with pytest.raises(RuntimeError, match="abort verified restore"):
            async with session_scope() as db:
                await quarantine(db, {})
    async with session_scope() as db:
        assert (await db.get_one(WorkAttempt, aid)).state == "waiting_job"
        assert await _receipts(db, actor, wid) == previous
        await quarantine(db, {})
    async with session_scope() as db:
        assert (await db.get_one(WorkAttempt, aid)).state == "succeeded"
        saved = await _receipts(db, actor, wid)
        assert saved[:1] == previous
        assert [r[0] for r in saved] == ["artifact", "tool_result"]
