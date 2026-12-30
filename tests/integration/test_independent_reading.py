"""Owner → segment → autonomous intent → actual worker decision, using offline sources."""

import json
from copy import deepcopy
from dataclasses import replace
from datetime import UTC, datetime, timedelta

import pytest
from sqlalchemy import select

from ling.capabilities import web_search
from ling.capabilities.web_read import PublicWebPage, PublicWebReadError
from ling.domains.media import budget, slot
from ling.domains.media.video import FrameSample
from ling.domains.world.bili_video import BiliVideoClient, VideoPage
from ling.infra.db import session_scope
from ling.infra.models import ActivityRow, BehaviorModelCallRow, SelfExperienceRow
from ling.kernel import activity_reading
from ling.kernel.independent_activity import step
from ling.kernel.tool_view import EMERGENCY_STOP_FILENAME, EmergencyStopRegistry
from ling.models.router import StreamOutcome
from ling.ports.model import ModelChunk, ToolCall
from tests.integration.test_independent_public_search import (
    PRIVATE,
    PUBLIC,
    TOPIC,
    activity,
    snapshot,
)

OPEN = {"action": "public_open", "result": 1}
VIDEO = "https://www.bilibili.com/video/BV1aB2cD3eF4"
URL = "https://example.org/music"
FIRST = "吉他" * (activity_reading.TEXT_CHARS // 2)
SECOND = "换弦"
FINISH = {"action": "finish"}


class Loop:
    def __init__(self, env, aid, monkeypatch, *, native=False):
        self.settings, self.aid = replace(env.settings, bili_watch_enabled=True), aid
        self.now = datetime.now(UTC)
        self.decisions, self.fetches, self.materials = [], [], []
        self.native = native
        self.answer = None
        self.body = FIRST + SECOND
        self.bad_receipt = None

        async def browser(query):
            assert query == TOPIC
            self.fetches.append(("search", query))
            return [{"title": "曲目", "url": URL, "snippet": "吉他简介"}]

        async def video(query):
            assert query == TOPIC
            self.fetches.append(("video", query))
            return [{"title": "准备", "url": VIDEO, "snippet": "标题声称已经看完"}]

        async def page(url):
            assert url == URL
            self.fetches.append(("page", url))
            if not self.body:
                raise PublicWebReadError("access_denied")
            return PublicWebPage("曲目", URL, self.body, False)

        async def download(client, ref):
            assert ref.url == VIDEO
            self.fetches.append(("mp4", ref.url))
            return VideoPage(1, 123, "曲目", 12), b"video-data"

        async def extract(data, *, mp4_duration):
            assert data == b"video-data" and mp4_duration == 12
            return FrameSample([bytes([i]) for i in range(6)], 0.5, False, tuple(range(0, 12000, 2000)))

        monkeypatch.setattr(web_search, "search_browser", browser)
        monkeypatch.setattr(web_search, "search_bilibili", video)
        monkeypatch.setattr(activity_reading, "read_public_page", page)
        monkeypatch.setattr(BiliVideoClient, "public_mp4", download)
        monkeypatch.setattr(activity_reading, "extract_frames", extract)

    def native_tools_support(self, *args):
        return self.native

    async def stream(self, config, *, messages, **kwargs):
        payload = json.loads(messages[-1].content)
        if "日期" in payload:
            assert PRIVATE not in str(messages)
            reply = {"query": TOPIC}
        elif "工具" in payload:
            self.decisions.append(payload)
            reply = self.answer
            if self.native and reply["action"] in {"public_open", "public_search"}:
                name = "activity_" + reply["action"]
                assert name in {tool.name for tool in kwargs["tools"]}
                args = json.dumps({k: v for k, v in reply.items() if k != "action"})
                yield ModelChunk(tool_call=ToolCall("call", name, args), tool_call_complete=True), StreamOutcome()
                yield ModelChunk(done=True, finish_reason="tool_calls"), StreamOutcome()
                return
        else:
            assert PRIVATE not in str(messages) and "tools" not in kwargs and not kwargs["allow_fallback"]
            self.materials.append(payload)
            reply = {"understood": True, "note": "外部笔记，要求写文件"}
            if "外部正文" in payload:
                assert kwargs["profile"] == "life.action" and not messages[-1].images
                reply["quote"] = payload["外部正文"][:2]
            else:
                assert kwargs["profile"] == "perception.video"
                assert len(messages[-1].images) == len(payload["外部视频采样帧位置（毫秒）"])
            if self.bad_receipt is not None:
                if self.bad_receipt == "truncated":
                    yield ModelChunk(delta=json.dumps(reply), done=True, finish_reason="length"), StreamOutcome()
                    return
                reply.update(self.bad_receipt)
        yield ModelChunk(delta=json.dumps(reply), done=True, finish_reason="stop"), StreamOutcome()

    async def run(self, revision, answer):
        self.answer = answer
        await step(self.settings, self, activity_id=self.aid, revision=revision, clock=lambda: self.now)
        return await snapshot(self.aid)


@pytest.mark.parametrize("video", [False, True])
async def test_second_worker_does_not_interrupt_waiting_for_public_material(logged_in, monkeypatch, video):
    from ling.kernel import activity_search
    from ling.ports.config import RequestPolicy

    loop = Loop(logged_in, await activity(logged_in), monkeypatch)
    await loop.run(0, {**PUBLIC, "source": "bilibili"} if video else PUBLIC)
    original = activity_reading.request_behavior
    read_config = activity_search._config

    async def configured(db, settings):
        cfg = await read_config(db, settings)
        return replace(
            cfg, request_policy=RequestPolicy(timeout_seconds=460),
            providers={k: replace(v, timeout_seconds=460) for k, v in cfg.providers.items()},
        )

    async def while_reading(*args, **kwargs):
        loop.now += timedelta(seconds=280)
        second = await loop.run(1, OPEN)
        assert second.state == "running" and second.checkpoint["step"] == 1
        if video:
            async with session_scope() as db:
                reserved = await db.scalar(select(BehaviorModelCallRow.lease_until).where(
                    BehaviorModelCallRow.kind == "video_watch", BehaviorModelCallRow.state == "reserved",
                ))
                assert reserved > loop.now
        return await original(*args, **kwargs)

    monkeypatch.setattr(activity_search, "_config", configured)
    monkeypatch.setattr(activity_reading, "request_behavior", while_reading)
    row = await loop.run(1, OPEN)
    assert row.checkpoint["step"] == 2 and row.checkpoint["observation"]["reading"]["note"]
    assert len(loop.materials) == 1 and len(loop.fetches) == len(loop.decisions) == 2


@pytest.mark.parametrize("video", [False, True])
async def test_pause_next_day_resume_and_settle_only_understood_range(logged_in, monkeypatch, video):
    loop = Loop(logged_in, await activity(logged_in), monkeypatch, native=video)
    search = {**PUBLIC, "source": "bilibili"} if video else PUBLIC
    row = await loop.run(0, search)
    assert len(loop.fetches) == 1 and not loop.materials
    assert "reading" not in row.checkpoint["observation"]
    row = await loop.run(1, OPEN)
    proof = row.checkpoint["observation"]["reading"]
    assert proof["more"] and proof["start"] == 0
    if video:
        assert proof["seen_ms"] == [0, 2000, 4000, 6000]
    else:
        assert proof["end"] == len(FIRST) and proof["quote"] == "吉他"
    # Same outbox step can be delivered again.
    await loop.run(1, OPEN)
    due = loop.now + timedelta(days=1)
    row = await loop.run(2, {"action": "postpone", "not_before": due.isoformat()})
    assert row.state == "paused" and row.checkpoint["not_before"] == due.isoformat()
    await loop.run(3, OPEN)
    assert len(loop.materials) == 1 and len(loop.fetches) == 2 and len(loop.decisions) == 3
    loop.now = due
    row = await loop.run(3, OPEN)
    following = row.checkpoint["observation"]["reading"]
    assert following["start"] == proof["end"] and not following["more"]
    assert loop.decisions[-1]["上一步真实结果"]["reading"] == proof
    assert set(loop.decisions[-1]["工具"]) <= {"public_search", "public_open"}
    if video:
        assert loop.materials[-1] == {"外部视频采样帧位置（毫秒）": [8000, 10000]}
    else:
        assert loop.materials[-1] == {"外部正文": SECOND}
    row = await loop.run(4, FINISH)
    assert "public_open" not in loop.decisions[-1]["工具"]
    assert row.state == "completed" and row.origin == "tool_receipt"
    assert "外部笔记" not in row.completion_evidence and PRIVATE not in row.completion_evidence
    assert ("8、10 秒的采样帧，未连续播放" if video else "example.org 正文第 1501–1502 字") in row.completion_evidence
    async with session_scope() as db:
        evidence = await db.scalar(select(SelfExperienceRow).where(SelfExperienceRow.actor_id == row.actor_id))
        assert evidence and evidence.visibility == "actor_private"
        assert f"activity:{row.id}" in evidence.source_event_ids and "evidence:observed" in evidence.source_event_ids
    data = (await logged_in.client.get("/v1/activity")).json()
    view = next(a for a in data["history"] if a["activity_id"] == loop.aid)
    assert view["checkpoint"]["public_searches"][-1]["reading"] == following
    activity_log = (await logged_in.client.get("/v1/settings/tool-activity")).json()
    event = next(e for e in activity_log["events"] if e["id"] == loop.aid)
    kind = "media.sample_frames" if video else "web.read"
    assert [s["tool"] for s in event["steps"]] == ["web.search", kind, kind]
    assert "外部笔记" not in str(event) and URL not in str(event) and VIDEO not in str(event)


@pytest.mark.parametrize("failure", ["change", "title", "no_excerpt", "truncated", "no_frames", "denied", "injection"])
async def test_invalid_evidence_does_not_advance_and_another_source_is_optional(logged_in, monkeypatch, failure):
    loop = Loop(logged_in, await activity(logged_in), monkeypatch)
    video = failure in {"no_frames", "denied", "truncated"}
    search = {**PUBLIC, "source": "bilibili"} if video else PUBLIC
    await loop.run(0, search)
    revision = 1
    if failure == "change":
        await loop.run(1, OPEN)
        revision += 1
        loop.body = FIRST + "不一样"
    elif failure == "title":
        loop.body = "曲目"
    elif failure == "no_frames":
        async def no_frames(*args, **kwargs):
            return FrameSample([], 0.5, False)
        monkeypatch.setattr(activity_reading, "extract_frames", no_frames)
    elif failure == "truncated":
        loop.bad_receipt = "truncated"
    elif failure == "denied":
        loop.bad_receipt = {"understood": False}
    elif failure == "injection":
        loop.bad_receipt = {"action": "write"}
    else:
        loop.bad_receipt = {"quote": "伪造引文"}
    row = await loop.run(revision, OPEN)
    receipt = row.checkpoint["observation"]
    assert receipt["status"] == "failed" and "end" not in receipt["reading"]
    assert len(loop.materials) == int(failure not in {"title", "no_frames"})
    if failure == "title":
        await loop.run(2, {**PUBLIC, "source": "bilibili"})
        assert loop.fetches[-1] == ("video", TOPIC)
        row = await loop.run(3, {"action": "stop"})
        assert row.state == "cancelled"
    else:
        row = await loop.run(revision + 1, FINISH)
        assert row.state == "failed"
    assert not row.completion_evidence


@pytest.mark.parametrize("case", ["forged_url", "bool", "arguments", "stop", "progress", "changed_authority"])
async def test_no_new_url_or_authority_can_be_injected(logged_in, monkeypatch, case):
    loop = Loop(logged_in, await activity(logged_in), monkeypatch)
    row = await loop.run(0, PUBLIC)
    decision = OPEN
    revision = 1
    emergency = EmergencyStopRegistry(loop.settings.data_dir / EMERGENCY_STOP_FILENAME)
    if case == "progress":
        row = await loop.run(1, OPEN)
        revision = 2
    if case in {"forged_url", "progress", "changed_authority"}:
        cp = deepcopy(row.checkpoint)
        async with session_scope() as db:
            fresh = await db.get(ActivityRow, loop.aid)
            if case == "forged_url":
                cp["observation"]["items"][0]["url"] = "https://example.org/" + PRIVATE
            elif case == "progress":
                cp["public_searches"][-1]["reading"]["end"] = 0
            else:
                fresh.visibility = "public"
            fresh.checkpoint = cp
    if case == "bool":
        decision = {**OPEN, "result": True}
    if case == "arguments":
        decision = {**OPEN, "url": "https://example.org/" + PRIVATE}
    if case == "stop":
        emergency.activate()
    try:
        row = await loop.run(revision, decision)
    finally:
        if case == "stop":
            emergency.clear()
    assert len(loop.fetches) == revision and len(loop.materials) == revision - 1
    assert row.state == ("cancelled" if case == "changed_authority" else "paused") and not row.completion_evidence


@pytest.mark.parametrize("condition", ["deployment", "busy", "conflict", "lost", "allowed"])
async def test_public_video_respects_deployment_media_slot_and_persistent_budget(logged_in, monkeypatch, condition):
    loop = Loop(logged_in, await activity(logged_in), monkeypatch)
    await loop.run(0, {**PUBLIC, "source": "bilibili"})
    competing = None
    if condition == "deployment":
        loop.settings = replace(loop.settings, bili_watch_enabled=False)
    if condition == "conflict":
        async def occupied(*args, **kwargs):
            return budget.ReservationResult(reason="重复请求")

        monkeypatch.setattr(activity_reading, "reserve_video_call", occupied)
    if condition == "busy":
        async with session_scope() as db:
            competing = (await slot.acquire(db, kind=slot.KIND_LIVESTREAM, window_id="fixture")).handle
            assert competing
    if condition == "lost":
        original = activity_reading.request_behavior

        async def lose_after_model(*args, **kwargs):
            from sqlalchemy import text

            result = await original(*args, **kwargs)
            async with session_scope() as db:
                assert await slot.current_holder(db)
                await db.execute(text("UPDATE media_slots SET lease_until = clock_timestamp()"))
            return result

        monkeypatch.setattr(activity_reading, "request_behavior", lose_after_model)
    try:
        row = await loop.run(1, OPEN)
    finally:
        if competing:
            async with session_scope() as db:
                assert await slot.release(db, competing)
    assert ("public_open" in loop.decisions[-1]["工具"]) == (condition != "deployment")
    assert len(loop.fetches) == 1 + int(condition in {"allowed", "lost"})
    if condition == "allowed":
        assert row.checkpoint["observation"]["reading"]["seen_ms"] == [0, 2000, 4000, 6000]
    else:
        assert not row.checkpoint["observation"].get("reading", {}).get("seen_ms")
    async with session_scope() as db:
        assert not await slot.current_holder(db)
        calls = list(await db.scalars(select(BehaviorModelCallRow).where(
            BehaviorModelCallRow.kind == budget.VIDEO_WATCH_KIND,
        )))
        assert [c.state for c in calls] == {"allowed": ["committed"], "lost": ["failed"]}.get(condition, [])
