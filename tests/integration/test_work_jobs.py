"""Only consume an explicitly linked receipt under its original grant."""

from datetime import timedelta

from ling.domains.media.jobs import JobState, ReadOutcome, claim_read_job, commit_read_outcome
from ling.domains.media.service import MediaEvidenceService
from ling.infra.db import session_scope
from ling.infra.models import utcnow
from tests.integration import test_desktop_tasks as desktop
from tests.integration import test_media_read_jobs as video
from tests.integration.test_desktop_tasks import linked as linked
from tests.integration.test_work import Model, advance, get, post


async def test_work_waits_for_authorized_video_and_discards_revoked_result(logged_in):
    e = logged_in
    await video._grant(e.subject_id)
    win = await video._session(e)
    async with session_scope() as db:
        svc = MediaEvidenceService(db, actor_id=e.settings.actor_id)
        ev = await svc.record(
            subject_id=e.subject_id,
            window_id=win,
            kind="video",
            media_ref="file:clip.mp4",
            source_event_id="fixture",
        )
    res = await video._create(e, win, ev.evidence_id)
    assert res.status_code == 202, res.text
    call = res.json()["call_id"]
    ref = "media:" + call
    menu = (await e.client.get("/v1/work-sources")).json()
    assert [x["ref"] for x in menu] == [ref] and "clip.mp4" not in str(menu)
    await post(e, dict(objective="越窗", job=ref, window_id=await video._session(e)), code=409)
    wid = (await post(e, dict(objective="整理场景", job=ref, window_id=win)))["id"]
    model = Model(dict(action="write", text="站台"))
    assert not await advance(e.settings, model)
    assert not model.inputs and (await get(e, wid))["spent"] == 0
    async with session_scope() as db:
        assert await claim_read_job(db, call_id=call, lease_owner="test")
        await MediaEvidenceService(db, actor_id=e.settings.actor_id).describe(
            ev.evidence_id, window_id=win, description="电车驶入站台"
        )
        assert await commit_read_outcome(
            db,
            call_id=call,
            lease_generation=1,
            outcome=ReadOutcome(state=JobState.succeeded, evidence_ref=ev.evidence_id),
        )
    assert await advance(e.settings, model, clock=lambda: utcnow() + timedelta(minutes=1))
    assert model.inputs[0]["关联作业"]["origin"] == "model_inference"
    assert model.inputs[0]["关联作业"]["description"] == "电车驶入站台"
    assert len(await video._jobs()) == 1
    seq = (await get(e, wid))["latest"]
    assert seq
    await video._grant(e.subject_id, granted=False)
    await video._grant(e.subject_id)
    await get(e, wid, f"/artifacts/{seq}", 404)
    assert (await e.client.get("/v1/work-sources")).json() == []
    assert not await advance(e.settings, model, clock=lambda: utcnow() + timedelta(minutes=2))
    assert len(model.inputs) == 1


async def test_work_uses_verified_desktop_state_without_copying_private_text(logged_in, linked):
    e = logged_in
    owner, companion = linked
    queued = await desktop._queue(owner)
    ref = "desktop:" + queued["id"]
    assert (await owner.get("/v1/work-sources")).json()[0]["ref"] == ref
    wid = (await post(e, dict(objective="记录核对结果", job=ref)))["id"]
    model = Model(dict(action="write", text="已核对"))
    assert not await advance(e.settings, model)
    assert not model.inputs
    editor = desktop.TestEditor()
    runner = desktop.DesktopCompanion(companion, editor)
    await runner.tick()
    await runner.tick()
    assert await advance(e.settings, model, clock=lambda: utcnow() + timedelta(minutes=1))
    assert model.inputs[0]["关联作业"] == {
        "kind": "desktop",
        "state": "succeeded",
        "verified": True,
    }
    assert "测试记事本" not in str(model.inputs)
    assert editor.steps == ["opened", "written", "read"] and (await get(e, wid))["latest"]
