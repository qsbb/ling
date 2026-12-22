"""Real outbox consumer, file fetch, frame extraction and commit. Only the model is local."""

import asyncio
import shutil
import subprocess

import pytest

from ling import worker
from ling.domains.media.service import ORIGIN_HUMAN, MediaEvidenceService
from ling.infra.db import session_scope
from ling.infra.models import MediaEvidenceRow, MediaReadJob
from ling.models.router import StreamOutcome
from ling.ports.model import ModelChunk
from tests.integration import test_media_read_jobs as video
from tests.integration.test_work import Model, advance, post

TEXT = "取样画面呈蓝色，不能判断地点"


class Viewer:
    def __init__(self, during=None):
        self.calls = []
        self.during = during

    async def stream(self, config, *, profile, messages, **kwargs):
        self.calls.append(profile)
        frames = messages[-1].images
        assert f"按时间排列的 {len(frames)} 帧" in messages[-1].content
        assert "不推断帧间动作" in messages[-1].content
        assert frames and all(frame.url.startswith("data:image/jpeg;base64,") for frame in frames)
        if self.during:
            await self.during()
        yield ModelChunk(delta=TEXT), StreamOutcome()
        yield ModelChunk(done=True, finish_reason="stop"), StreamOutcome()


async def seed_clip(e, monkeypatch, viewer):
    ffmpeg = shutil.which("ffmpeg")
    if not ffmpeg:
        pytest.skip("需要 ffmpeg 生成及读取本地样本")
    clip = e.settings.data_dir / "media" / "ocean.mp4"
    clip.parent.mkdir(parents=True, exist_ok=True)
    subprocess.run(
        [
            ffmpeg,
            "-loglevel",
            "error",
            "-f",
            "lavfi",
            "-i",
            "color=c=blue:s=160x96:r=4:d=1",
            "-c:v",
            "mpeg4",
            "-y",
            str(clip),
        ],
        check=True,
        timeout=15,
    )
    monkeypatch.setattr(worker, "get_settings", lambda: e.settings)
    monkeypatch.setattr(worker, "_MEMORY_ROUTER", viewer)
    await video._grant(e.subject_id)
    win = await video._session(e)
    async with session_scope() as db:
        ev = await MediaEvidenceService(db, actor_id=e.settings.actor_id).record(
            subject_id=e.subject_id,
            window_id=win,
            kind="video",
            media_ref="file:" + str(clip),
            source_event_id="seaside",
        )
    return win, ev.evidence_id


async def test_completed_read_survives_worker_session_and_replay(logged_in, monkeypatch):
    e = logged_in
    viewer = Viewer()
    win, eid = await seed_clip(e, monkeypatch, viewer)
    result = await video._create(e, win, eid)
    assert result.status_code == 202
    call = result.json()["call_id"]
    (event,) = await video._events()
    assert event.payload["call_id"] == call
    await worker.handle_media_video_read(event.payload)
    row = await video._job(call)
    assert len(viewer.calls) == 1
    assert (row.state, row.result_ref) == ("succeeded", eid), row.error_code
    async with session_scope() as db:
        current = await MediaEvidenceService(db, actor_id=e.settings.actor_id).get(
            eid, window_id=win
        )
        assert current.description == TEXT and current.description_origin == "model_inference"
    api = (await e.client.get(f"/v1/sessions/{win}/media/read-jobs/{call}")).json()
    assert api["result_ref"] == eid and api["state"] == "succeeded"
    await worker.handle_media_video_read(event.payload)
    assert len(viewer.calls) == 1
    await post(e, dict(objective="记录这段画面的线索", job="media:" + call, window_id=win))
    writer = Model(dict(action="write", text="只看到蓝色"))
    assert await advance(e.settings, writer)
    assert writer.inputs[0]["关联作业"]["description"] == TEXT


@pytest.mark.parametrize("change", ["replace", "cancel", "edit", "consent", "lease"])
async def test_late_video_description_cannot_overwrite_another_decision(
    logged_in, monkeypatch, change
):
    e = logged_in
    changed = []

    async def change_source():
        if change == "consent":
            await video._grant(e.subject_id, granted=False)
            await video._grant(e.subject_id)
        async with session_scope() as db:
            job = await db.get(MediaReadJob, call, with_for_update=True)
            evidence = await db.get(MediaEvidenceRow, eid, with_for_update=True)
            if change == "replace":
                evidence.media_ref = "file:another.mp4"
            if change == "lease":
                job.lease_generation += 1
                job.state = "unknown"
            if change in {"edit", "cancel"}:
                await MediaEvidenceService(db, actor_id=e.settings.actor_id).describe(
                    eid,
                    window_id=win,
                    description="我看见的是一片蓝布",
                    description_origin=ORIGIN_HUMAN,
                )
        if change == "cancel":
            response = await e.client.post(f"/v1/sessions/{win}/media/read-jobs/{call}/cancel")
            assert response.is_success, response.text
        changed.append(change)

    viewer = Viewer(change_source)
    win, eid = await seed_clip(e, monkeypatch, viewer)
    call = (await video._create(e, win, eid)).json()["call_id"]
    (event,) = await video._events()
    async with asyncio.timeout(30):
        await worker.handle_media_video_read(event.payload)
    assert changed == [change]
    row = await video._job(call)
    assert row.state in {"cancelled", "unknown", "failed", "expired"} and row.result_ref is None
    if change in {"cancel", "lease"}:
        assert row.state == ("cancelled" if change == "cancel" else "unknown")
    async with session_scope() as db:
        evidence = await db.get(MediaEvidenceRow, eid)
        assert evidence.description == (
            "我看见的是一片蓝布" if change in {"edit", "cancel"} else None
        )
        assert not evidence.describe_failed_at
    await worker.handle_media_video_read(event.payload)
    assert len(viewer.calls) == 1


async def test_cached_human_description_keeps_its_origin(logged_in, monkeypatch):
    e = logged_in
    viewer = Viewer()
    win, eid = await seed_clip(e, monkeypatch, viewer)
    async with session_scope() as db:
        await MediaEvidenceService(db, actor_id=e.settings.actor_id).describe(
            eid, window_id=win, description="蓝布", description_origin=ORIGIN_HUMAN
        )
    call = (await video._create(e, win, eid)).json()["call_id"]
    (event,) = await video._events()
    await worker.handle_media_video_read(event.payload)
    assert (await video._job(call)).state == "succeeded" and not viewer.calls
    async with session_scope() as db:
        original = await db.get(MediaEvidenceRow, eid)
        assert original.description == "蓝布" and original.description_origin == ORIGIN_HUMAN


async def test_lost_result_write_rolls_back_candidate_description(logged_in, monkeypatch):
    from ling.domains.media import jobs

    e = logged_in
    viewer = Viewer()
    win, eid = await seed_clip(e, monkeypatch, viewer)
    call = (await video._create(e, win, eid)).json()["call_id"]
    (event,) = await video._events()
    commit = jobs.commit_read_outcome
    staged = []

    async def lost(session, **kwargs):
        if kwargs["outcome"].succeeded:
            candidate = await session.get(MediaEvidenceRow, eid)
            staged.append(candidate.description)
            return False
        return await commit(session, **kwargs)

    monkeypatch.setattr(jobs, "commit_read_outcome", lost)
    await worker.handle_media_video_read(event.payload)
    assert staged == [TEXT] and (await video._job(call)).state == "unknown"
    async with session_scope() as db:
        assert (await db.get(MediaEvidenceRow, eid)).description is None
    await worker.handle_media_video_read(event.payload)
    assert len(viewer.calls) == 1
