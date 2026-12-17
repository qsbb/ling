"""The owner's selected original clip, through an approved work call and the media worker."""

import asyncio
from datetime import timedelta

import pytest
from sqlalchemy import select

from ling import worker
from ling.infra.db import session_scope
from ling.infra.models import MediaEvidenceRow, OutboxEvent, Window, utcnow
from ling.kernel.work import calls
from ling.settings.refresh import current_revision
from tests.integration import test_media_read_jobs as video
from tests.integration.test_media_video_persistence import TEXT, Viewer, seed_clip
from tests.integration.test_tools_turn_wiring import _bind_model
from tests.integration.test_work import Model, advance, command, configure, get, post
from tests.integration.test_work_tools import invoke

WATCH = "media.watch_video"


async def events():
    async with session_scope() as db:
        return list(
            await db.scalars(select(OutboxEvent).where(OutboxEvent.topic == "work.video.read"))
        )


async def select_clip(e, monkeypatch, viewer):
    await _bind_model(e, enabled=True, kind="local", video_profile=True)
    win, eid = await seed_clip(e, monkeypatch, viewer)
    async with session_scope() as db:
        monkeypatch.setattr(worker, "_SECRET_CACHE_REVISION", await current_revision(db))
    assert (await e.client.get("/v1/work-sources")).json() == []
    await configure(e, background_tools=["video"])
    menu = (await e.client.get("/v1/work-sources")).json()
    assert [j["ref"] for j in menu] == ["video:" + eid] and "ocean" not in str(menu)
    assert menu[0]["window_id"] == win
    body = dict(objective="根据视频写一条线索", window_id=win, job=menu[0]["ref"])
    await post(e, dict(body, window_id=await video._session(e)), code=409)
    wid = (await post(e, body))["id"]
    return win, eid, wid


async def request(e, monkeypatch, viewer):
    win, eid, wid = await select_clip(e, monkeypatch, viewer)
    ask = Model(invoke(WATCH))
    assert await advance(e.settings, ask)
    assert WATCH in str(ask.inputs[0]["可用工具"]) and not ask.inputs[0]["可用助手"]
    who = next(a for a in (await get(e, wid))["attempts"] if a["runner"] == "tool")
    assert who["state"] == "approval"
    proposal = who["tool_proposal"]
    assert proposal["kind"] == "video" and proposal["args"]["evidence_id"] == eid
    assert "fixture-chat" in proposal["destination"] and "ocean" not in str(proposal)
    assert not await events() and not await video._jobs() and not viewer.calls
    return win, eid, wid, who["id"]


async def enqueue(e, monkeypatch, viewer):
    win, eid, wid, aid = await request(e, monkeypatch, viewer)
    await command(e, wid, "approve_tool", target=aid)
    assert not await video._jobs()
    await asyncio.gather(calls.dispatch(e.settings), calls.dispatch(e.settings))
    (job,) = await video._jobs()
    (event,) = await events()
    assert aid == job.call_id == event.payload["call_id"]
    assert job.window_id == win and job.evidence_id == eid and job.state == "pending"
    before = (await get(e, wid))["spent"]
    later = utcnow() + timedelta(seconds=3)
    assert not await advance(e.settings, Model(), clock=lambda: later)
    assert (await get(e, wid))["spent"] == before
    return win, eid, wid, aid, event.payload


async def test_video_approval_to_the_next_permitted_decision(logged_in, monkeypatch):
    e = logged_in
    viewer = Viewer()
    win, eid, wid, aid, payload = await enqueue(e, monkeypatch, viewer)
    assert "work.video.read" in worker.MEDIA_EXCLUDED_FROM_MAIN_WORKER
    assert await worker.drain_outbox(limit=1, only_topic="work.video.read") == 1
    await worker.handle_media_video_read(payload)
    job = await video._job(aid)
    assert (job.state, job.error_code, job.result_ref) == ("succeeded", None, eid)
    assert len(viewer.calls) == 1 and job.result_digest
    later = utcnow() + timedelta(seconds=10)
    assert await calls.dispatch(e.settings, clock=lambda: later)
    writer = Model(dict(action="write", text="样片以蓝色为主"))
    assert await advance(e.settings, writer, clock=lambda: later)
    view = writer.inputs[0]
    assert view["关联作业"] == dict(
        kind="media", state="succeeded", description=TEXT, origin="model_inference"
    )
    assert (await get(e, wid))["job_result"] == view["关联作业"]
    obs = view["上一步观察"]
    assert obs["call"] == aid and obs["outcome"] == "succeeded"
    assert WATCH not in str(view["可用工具"]) and TEXT not in str(obs)
    assert (
        len(
            [
                ev
                for ev in await get(e, wid, "/events")
                if ev["kind"] == "tool_result" and ev["activity"]
            ]
        )
        == 1
    )
    ref = (await get(e, wid))["latest"]
    assert ref
    await video._grant(e.subject_id, granted=False)
    await video._grant(e.subject_id)
    await get(e, wid, f"/artifacts/{ref}", code=404)
    assert not await advance(e.settings, Model(), clock=lambda: later)


@pytest.mark.parametrize(
    "change",
    [
        "cancel",
        "pause",
        "forget",
        "withdraw",
        "stop_tool",
        "disabled",
        "window",
        "model",
        "original",
    ],
)
async def test_queued_video_rechecks_at_worker_entry(logged_in, monkeypatch, change):
    e = logged_in
    viewer = Viewer()
    win, eid, wid, aid, payload = await enqueue(e, monkeypatch, viewer)
    if change == "window":
        async with session_scope() as db:
            (await db.get(Window, win)).external_tools_revision += 1
    elif change == "original":
        async with session_scope() as db:
            (await db.get(MediaEvidenceRow, eid)).media_ref = "file:replaced.mp4"
    elif change == "disabled":
        await configure(e, background_tools=[])
    elif change == "model":
        await _bind_model(e, enabled=True, kind="local", video_profile=False)
    else:
        await command(e, wid, change, **({"target": aid} if change == "stop_tool" else {}))
    await worker.handle_media_video_read(payload)
    job = await video._job(aid)
    assert job.state == "cancelled" and not job.model_started_at
    assert not viewer.calls and not job.result_ref
    assert len(await video._jobs()) == 1


@pytest.mark.parametrize("change", ["while_running", "after_success"])
async def test_video_cancel_accounts_for_real_prior_activity_only(logged_in, monkeypatch, change):
    e = logged_in
    control = []

    async def during():
        if change == "while_running":
            await command(e, wid, "cancel")
            control.append(True)

    viewer = Viewer(during)
    win, eid, wid, aid, payload = await enqueue(e, monkeypatch, viewer)
    await worker.handle_media_video_read(payload)
    if change == "after_success":
        await command(e, wid, "cancel")
    assert len(viewer.calls) == 1 and bool(control) == (change == "while_running")
    assert (await get(e, wid))["state"] == "cancelled"
    results = [
        ev for ev in await get(e, wid, "/events") if ev["kind"] == "tool_result" and ev["activity"]
    ]
    assert len(results) == int(change == "after_success")
    async with session_scope() as db:
        saved = (await db.get(MediaEvidenceRow, eid)).description
        assert saved == (TEXT if change == "after_success" else None)
    assert not await calls.dispatch(e.settings, clock=lambda: utcnow() + timedelta(hours=1))


async def test_video_loses_authority_after_frame_sampling(logged_in, monkeypatch):
    from ling.domains.media import describe

    e = logged_in
    viewer = Viewer()
    win, eid, wid, aid, payload = await enqueue(e, monkeypatch, viewer)
    extract = describe.extract_frames
    samples = []

    async def while_sampling(*args, **kwargs):
        frames = await extract(*args, **kwargs)
        samples.append(frames.count)
        await configure(e, background_tools=[])
        return frames

    monkeypatch.setattr(describe, "extract_frames", while_sampling)
    await worker.handle_media_video_read(payload)
    assert samples and samples[0] > 0 and not viewer.calls
    assert (await video._job(aid)).state == "cancelled"


async def test_video_cannot_take_over_an_ordinary_job(logged_in, monkeypatch):
    e = logged_in
    viewer = Viewer()
    win, eid, wid, aid = await request(e, monkeypatch, viewer)
    ordinary = await video._create(e, win, eid)
    assert ordinary.status_code == 202
    await command(e, wid, "approve_tool", target=aid)
    assert await calls.dispatch(e.settings)
    assert not await events()
    (item,) = await video._jobs()
    assert item.call_id == ordinary.json()["call_id"] and item.state == "pending"
    writer = Model(dict(action="ask", text="已有作业，要等它吗"))
    assert await advance(e.settings, writer)
    assert writer.inputs[0]["上一步观察"]["outcome"] == "denied"
    assert writer.inputs[0]["关联作业"] is None
    await command(e, wid, "cancel")
    assert (await video._job(item.call_id)).state == "pending"


@pytest.mark.parametrize("revision", ["origin", "description", "missing_digest"])
async def test_video_revision_between_receipt_and_collect(logged_in, monkeypatch, revision):
    from ling.domains.media.service import ORIGIN_HUMAN, MediaEvidenceService

    e = logged_in
    viewer = Viewer()
    win, eid, wid, aid, payload = await enqueue(e, monkeypatch, viewer)
    await worker.handle_media_video_read(payload)
    assert (await video._job(aid)).state == "succeeded" and viewer.calls
    async with session_scope() as db:
        evidence = await db.get(MediaEvidenceRow, eid)
        if revision == "missing_digest":
            from ling.infra.models import MediaReadJob

            (await db.get(MediaReadJob, aid)).result_digest = None
        else:
            original_time = evidence.updated_at
            await MediaEvidenceService(db, actor_id=e.settings.actor_id).describe(
                eid,
                window_id=win,
                description=TEXT if revision == "origin" else "已纠正的原件",
                description_origin=ORIGIN_HUMAN if revision == "origin" else "model_inference",
            )
            evidence.updated_at = original_time
    later = utcnow() + timedelta(seconds=10)
    assert await calls.dispatch(e.settings, clock=lambda: later)
    writer = Model(dict(action="ask", text="需要重新核对吗"))
    assert await advance(e.settings, writer, clock=lambda: later)
    assert writer.inputs[0]["上一步观察"]["outcome"] == "discarded"
    assert writer.inputs[0]["关联作业"] is None
    assert TEXT not in str(writer.inputs) and "已纠正的原件" not in str(writer.inputs)
