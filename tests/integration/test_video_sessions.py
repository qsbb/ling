"""Real API → persisted activity events → decision → verified evidence → owner projection."""

import asyncio
import json
import re
from datetime import UTC, datetime, timedelta

import pytest
from sqlalchemy import select

from ling.domains.activity.service import ActivityService
from ling.domains.consent.service import ConsentService
from ling.domains.media import slot
from ling.domains.media.video import FrameSample
from ling.domains.world.bili_video import BiliVideoClient, VideoPage
from ling.infra.db import session_scope
from ling.infra.models import ActivityRow, OutboxEvent, SelfExperienceRow
from ling.infra.video_library import VideoObservation
from ling.kernel import video_reading
from ling.kernel.independent_activity import step
from ling.models.router import StreamOutcome
from ling.ports.model import ModelChunk
from tests.integration.test_independent_public_search import PRIVATE, activity, snapshot
from tests.integration.test_video_library import BILI, BV, OTHER, SHORT, mock_catalog, photos


class Playback:
    def __init__(self, env, monkeypatch):
        self.env = env
        mock_catalog(env, monkeypatch)
        self.settings = env.app.state.settings
        self.clock = datetime.now(UTC)
        self.action = None
        self.instructions = []
        self.seen = []
        self.prompts = []
        self.downloads = []
        self.confirm = True
        self.during = None
        self.version = b"v1"
        self.cid = None

        async def download(_client, ref):
            self.downloads.append((ref.bvid, ref.page))
            return VideoPage(ref.page, self.cid or ref.page * 11, "封面", 12), ref.bvid.encode() + self.version

        async def extract(data, *, mp4_duration):
            assert mp4_duration == 12
            return FrameSample([bytes([i + 1]) for i in range(6)], .5, False, tuple(range(0, 12000, 2000)))

        monkeypatch.setattr(BiliVideoClient, "public_mp4", download)
        monkeypatch.setattr(video_reading, "extract_frames", extract)

    async def stream(self, config, *, messages, **kwargs):
        data = json.loads(messages[-1].content)
        if "候选" in data or "工具" in data:
            self.instructions.append(messages[0].content)
            self.prompts.append(data)
            result = self.action
        else:
            assert "私下附言" not in str(messages) and "tools" not in kwargs
            self.seen.append(data)
            if callback := self.during:
                self.during = None
                await callback()
            result = {"understood": self.confirm, "note": "蓝色的街角。"}
            if "字幕" in data or "作品简介" in data:
                result["quote"] = next(iter(data.values()))[:2]
            else:
                assert kwargs["profile"] == "perception.video" and messages[-1].images
        yield ModelChunk(delta=json.dumps(result), done=True, finish_reason="stop"), StreamOutcome()

    async def enqueue(self, links):
        response = await self.env.client.post(BILI + "/items", json={
            "links": links, "message": "私下附言", "action": "suggest",
        })
        assert response.status_code == 200, response.text
        return [v["item_id"] for v in response.json()["results"]]

    async def start(self, key, item_id=None, *, platform=BILI, replay=False):
        response = await self.env.client.post(platform + "/sessions", json={
            "request_id": key, "item_id": item_id, "replay": replay,
        })
        assert response.status_code == 200, response.text
        self.aid = response.json()["id"]
        return response.json()

    async def control(self, action, version=0):
        return await self.env.client.post(BILI + "/sessions/" + self.aid, json={"action": action, "version": version})

    async def advance(self, revision, action, number=None):
        self.action = {"action": action, **({"number": number} if number else {})} if isinstance(action, str) else action
        async with session_scope() as db:
            evt = await db.get_one(OutboxEvent, f"step_{self.aid}_{revision}")
            assert evt.topic == "activity.intent.step" and evt.payload["step"] == revision
        await step(self.settings, self, activity_id=self.aid, revision=revision, clock=lambda: self.clock)
        return await snapshot(self.aid)


async def test_later_example_saves_only_the_selected_video_without_watching(logged_in, monkeypatch):
    player = Playback(logged_in, monkeypatch)
    one, two = await player.enqueue([BV, OTHER])
    await player.start("later", one)
    assert (await player.advance(0, {"action": "later"})).state == "paused"
    example = re.search(r'\{[^{}]*"later"[^{}]*\}', player.instructions[0])
    assert example
    later = json.loads(example.group())
    assert later["number"] in (1, 2)
    assert (await player.control("resume", 1)).status_code == 200
    await player.advance(2, later)
    for number, item_id in enumerate((one, two), 1):
        detail = (await logged_in.client.get(BILI + "/items/" + item_id)).json()
        selected = number == later["number"]
        assert detail["item"]["saved"] is selected
        assert detail["item"]["suggestions"][0]["state"] == ("later" if selected else "pending")
        assert not detail["history"]
    assert not player.downloads and not player.seen


async def test_cross_activity_resume_and_skip_are_distinct(logged_in, monkeypatch):
    player = Playback(logged_in, monkeypatch)
    one, two = await player.enqueue([BV + "?p=2", OTHER])
    first = await player.start("invite-1", one)
    assert first["id"] == (await player.start("invite-1", one))["id"]
    assert not player.downloads
    another = await logged_in.client.post(BILI + "/sessions", json={"request_id": "other"})
    assert another.status_code == 409
    await player.advance(0, "frames", 1)
    await player.advance(0, "frames", 1)
    assert player.downloads == [(BV, 2)]
    assert player.seen == [{"本批画面位置（毫秒）": [0, 2000, 4000, 6000]}]
    result = (await logged_in.client.get(BILI)).json()
    assert result["session"]["count"] == 1
    assert result["recent"][0]["suggestions"][0]["state"] == "opened"
    assert "digest" not in str(result)
    await player.advance(1, "skip", 2)
    assert len(player.seen) == 1
    row = await player.advance(2, "finish")
    assert row.state == "completed" and row.origin == "tool_receipt"
    assert "私下附言" not in str(row.checkpoint)
    async with session_scope() as db:
        assert await db.scalar(select(SelfExperienceRow))
        assert await slot.current_holder(db) is None
    path = BILI + "/items/"
    skipped = (await logged_in.client.get(path + two)).json()
    assert skipped["history"] == [] and skipped["item"]["suggestions"][0]["state"] == "skipped"
    assert (await logged_in.client.get(BILI + "/items?view=continue")).json()["items"][0]["id"] == one
    player.clock += timedelta(days=1)
    second = await player.start("invite-2", one)
    assert first["id"] != second["id"]
    await player.advance(0, "frames", 1)
    assert player.seen[-1] == {"本批画面位置（毫秒）": [8000, 10000]}
    detail = (await logged_in.client.get(path + one)).json()
    assert detail["item"]["progress"]["frames"]["seen_ms"] == list(range(0, 12000, 2000))
    assert [h["activity_id"] for h in detail["history"]] == [second["id"], first["id"]]
    assert not (await logged_in.client.get(BILI + "/items?view=continue")).json()["items"]


@pytest.mark.parametrize("case", ["manual", "focus", "withdraw", "forget", "rejected", "changed_part"])
async def test_late_or_unverified_evidence_does_not_advance(logged_in, monkeypatch, case):
    player = Playback(logged_in, monkeypatch)
    one, = await player.enqueue([BV])
    started = await player.start("first", one)
    path = BILI + "/items/" + one

    async def interrupt():
        if case == "manual":
            response = await player.control("pause")
            assert response.status_code == 200 and response.json()["manual"]
        elif case == "focus":
            async with session_scope() as db:
                assert await ActivityService(db, actor_id=player.settings.actor_id).switch_to_conversation(
                    window_id="other", expected_activity_id=player.aid, receipt_ref="turn:focus", at=player.clock,
                )
        else:
            item = started["items"][0]
            response = await logged_in.client.post(path, json={
                "action": "remove" if case == "forget" else "withdraw",
                "revision": item["revision"], "suggestion_id": item["suggestions"][0]["id"],
            })
            assert response.status_code == 200
    if case == "rejected":
        player.confirm = False
    elif case == "changed_part":
        player.cid = 999
    else:
        player.during = interrupt
    row = await player.advance(0, "frames", 1)
    if case == "changed_part":
        assert not player.seen
    if case in ("manual", "focus"):
        assert row.state == "paused"
    async with session_scope() as db:
        assert await slot.current_holder(db) is None
        assert not await db.scalar(select(VideoObservation))
    assert not (await logged_in.client.get(BILI)).json()["recent"]
    if case == "manual":
        assert (await player.control("resume", 0)).status_code == 409
        assert (await player.control("resume", 1)).status_code == 200
        await player.advance(2, "frames", 1)
        assert len((await logged_in.client.get(path)).json()["history"]) == 1
    if case == "forget":
        assert (await logged_in.client.get(path)).status_code == 404


async def test_own_life_may_choose_a_private_queue_but_cannot_mix_it_into_search(logged_in, monkeypatch):
    player = Playback(logged_in, monkeypatch)
    await player.enqueue([BV + "?p=2&t=4"])
    player.aid = await activity(logged_in)
    row = await player.advance(0, {"action": "video_library", "platform": "bilibili"})
    assert "video_library" in player.prompts[0]["工具"]
    assert "私下附言" not in str(player.prompts[0])
    assert row.checkpoint["video_session"]["platform"] == "bilibili"
    await player.advance(1, "frames", 1)
    assert PRIVATE not in str(player.prompts[1]) and "私下附言" in str(player.prompts[1])
    assert player.seen[0]["本批画面位置（毫秒）"] == [4000, 6000, 8000, 10000]
    assert (await player.advance(2, "finish")).state == "completed"
    assert "私下附言" not in (await logged_in.client.get("/v1/activity")).text


async def test_local_gallery_permission_and_page_numbers(logged_in, monkeypatch):
    player = Playback(logged_in, monkeypatch)
    added = await logged_in.client.post(SHORT + "/local", data={"title": "窗外", "authorized": "true"},
                                        files=list(photos()))
    item = added.json()["item_id"]
    assert (await logged_in.client.post(SHORT + "/sessions", json={"request_id": "denied"})).status_code == 403
    async with session_scope() as db:
        await ConsentService(db).grant(subject_id=logged_in.subject_id, scope="media.inbound")
        await ConsentService(db).grant(subject_id=logged_in.subject_id, scope="media_upload")
    await player.start("local", item, platform=SHORT)
    await player.advance(0, "album", 1)
    assert player.seen == [{"本次图片序号": 1}]
    async with session_scope() as db:
        await ConsentService(db).revoke(subject_id=logged_in.subject_id, scope="media.inbound")
    assert (await player.advance(1, "album", 1)).state == "paused"
    assert player.seen == [{"本次图片序号": 1}]
    assert (await logged_in.client.get(SHORT + "/items/" + item)).json()["item"]["progress"]["album"]["page"] == 1
    assert not player.downloads


@pytest.mark.parametrize("slow", ["choosing", "reading", "leases"])
async def test_video_step_holds_each_request_through_recovery(logged_in, monkeypatch, slow):
    from dataclasses import replace

    from sqlalchemy import text

    from ling.infra.models import BehaviorModelCallRow
    from ling.kernel import video_sessions, video_worker
    from ling.ports.config import RequestPolicy

    player = Playback(logged_in, monkeypatch)
    effective = video_worker.effective
    generate = player.stream

    async def configured(db, settings):
        cfg = await effective(db, settings)
        return replace(
            cfg, request_policy=RequestPolicy(timeout_seconds=460),
            providers={k: replace(p, timeout_seconds=460) for k, p in cfg.providers.items()},
        )

    async def concurrent(config, *, messages, **kwargs):
        phase = "choosing" if kwargs["profile"] == "life.action" else "reading"
        if phase == "reading" and slow == "leases":
            async with session_scope() as db:
                remaining = await db.scalar(text(
                    "SELECT EXTRACT(EPOCH FROM lease_until - clock_timestamp()) "
                    "FROM media_slots WHERE phase = 'active'"
                ))
                assert remaining > 460
                reserved = await db.scalar(select(BehaviorModelCallRow.lease_until).where(
                    BehaviorModelCallRow.kind == "video_watch", BehaviorModelCallRow.state == "reserved",
                ))
                assert reserved > player.clock + timedelta(seconds=460)
        elif phase == slow:
            player.clock += timedelta(seconds=330)
            async with session_scope() as db:
                await video_sessions.recover(db, player.settings.actor_id, player.clock)
            await player.advance(0, "frames", 1)
        elif slow == "reading" and phase == "choosing":
            player.clock += timedelta(seconds=180)
        async for result in generate(config, messages=messages, **kwargs):
            yield result

    monkeypatch.setattr(video_worker, "effective", configured)
    monkeypatch.setattr(player, "stream", concurrent)
    await player.enqueue([BV])
    await player.start("long-video")
    result = await player.advance(0, "frames", 1)
    assert len(player.prompts) == len(player.seen) == len(player.downloads) == 1
    assert result.checkpoint["video_session"]["count"] == 1


async def test_two_workers_claim_same_batch_once_and_reject_user_completion(logged_in, monkeypatch):
    player = Playback(logged_in, monkeypatch)
    await player.enqueue([BV])
    await player.start("race")
    invalid = await logged_in.client.post("/v1/activity/" + player.aid + "/transition", json={
        "to_state": "completed", "completion_evidence": "来自页面的说法",
    })
    assert invalid.status_code == 409
    await asyncio.gather(player.advance(0, "frames", 1), player.advance(0, "frames", 1))
    assert len(player.downloads) == len(player.seen) == 1
    async with session_scope() as db:
        row = await db.get_one(ActivityRow, player.aid)
        assert row.checkpoint["step"] == 1


async def test_multi_item_loop_and_subtitle_quote_never_becomes_frame_evidence(logged_in, monkeypatch):
    from contextlib import asynccontextmanager

    from ling.domains.world import bili_watch
    from ling.domains.world.bili_video import SubtitleCue, SubtitleTrack

    player = Playback(logged_in, monkeypatch)
    ids = await player.enqueue([BV + "?p=2&t=12", OTHER])
    original = bili_watch._open_client

    async def captions(video_id, cid):
        assert (video_id, cid) == (BV, 22)
        return SubtitleTrack("zh", tuple(SubtitleCue(i, f"第{i}句") for i in range(60)))

    @asynccontextmanager
    async def provider():
        async with original() as client:
            client.subtitles = captions
            yield client

    monkeypatch.setattr(bili_watch, "_open_client", provider)
    await player.start("many", ids[0])
    await player.advance(0, "subtitles", 1)
    await player.advance(1, "frames", 2)
    await player.advance(2, "subtitles", 1)
    assert player.seen[0]["字幕"].startswith("第12句") and player.seen[2]["字幕"].startswith("第52句")
    assert (await player.advance(3, "finish")).state == "completed"
    items = (await logged_in.client.get(BILI + "/items?view=history")).json()["items"]
    assert len(items) == 2
    first = next(i for i in items if i["id"] == ids[0])
    assert set(first["progress"]) == {"subtitles"}
    assert first["progress"]["subtitles"]["ranges"] == [[12, 60]]
    assert first["progress"]["subtitles"]["count"] == 48
    assert len((await logged_in.client.get(BILI + "/items/" + ids[0])).json()["history"]) == 2


async def test_stale_claim_can_resume_without_replaying_old_step(logged_in, monkeypatch):
    from ling.kernel import video_sessions

    player = Playback(logged_in, monkeypatch)
    await player.enqueue([BV])
    await player.start("orphan")
    async with session_scope() as db:
        row = await db.get_one(ActivityRow, player.aid)
        v = row.checkpoint["video_session"]
        video_sessions.replace_state(row, {**v, "stage": "reading", "claim": {"token": "x", "at": player.clock.isoformat()}})
    player.clock += timedelta(hours=1)
    async with session_scope() as db:
        await video_sessions.recover(db, player.settings.actor_id, player.clock)
    assert (await player.advance(0, "frames", 1)).state == "paused"
    assert not player.seen
    assert (await player.control("resume", 1)).status_code == 200
    await player.advance(2, "frames", 1)
    assert len(player.seen) == 1


async def test_no_advance_with_changed_bytes_or_forged_action(logged_in, monkeypatch):
    player = Playback(logged_in, monkeypatch)
    item, = await player.enqueue([BV])
    await player.start("a")
    await player.advance(0, "frames", 1)
    await player.advance(1, "finish")
    await player.start("b", item)
    player.version = b"edited"
    row = await player.advance(0, "frames", 1)
    assert "版本" in row.checkpoint["video_session"]["reason"]
    assert len(player.seen) == 1
    assert (await player.advance(1, {"action": "frames", "number": 1, "url": "x"})).state == "paused"
    assert len(player.downloads) == 2 and len(player.seen) == 1
    result = await logged_in.client.get(BILI + "/items/" + item)
    assert len(result.json()["history"]) == 1


@pytest.mark.parametrize("role", ["life.action", "perception.video"])
async def test_provider_outage_is_not_reported_as_missing_material(logged_in, monkeypatch, role):
    from ling.ports.model import ModelError, ModelErrorKind

    player = Playback(logged_in, monkeypatch)
    (item,) = await player.enqueue([BV])
    await player.start("outage", item)
    original = player.stream

    async def unavailable(*args, **kw):
        if kw["profile"] == role:
            raise ModelError(ModelErrorKind.unavailable, "upstream failure", http_status=502)
        async for chunk in original(*args, **kw):
            yield chunk

    monkeypatch.setattr(player, "stream", unavailable)
    row = await player.advance(0, "frames", 1)
    summary = row.checkpoint["video_session"]
    assert "模型服务不可用" in summary["reason"] and "upstream" not in str(summary)
    assert summary["count"] == 0
    assert not (await logged_in.client.get(BILI)).json()["recent"]
    if role == "life.action":
        assert row.state == "paused" and player.downloads == []
    else:
        assert summary["tried"] == [[1, "frames"]]


async def test_world_links_only_retained_observations_in_the_owners_activity(logged_in, monkeypatch):
    from sqlalchemy import update

    from ling.infra.models import User

    client = logged_in.client
    player = Playback(logged_in, monkeypatch)
    one, two = await player.enqueue([BV + "?p=2", OTHER])
    first = await player.start("trip", one)
    await player.advance(0, "frames", 1)
    await player.advance(1, "frames", 1)
    await player.advance(2, "finish")
    aid = first["id"]
    expected = [{"item_id": one, "batches": 2, "platform": "bilibili", "title": "街角", "page": 2}]

    async def world():
        for path, field in (("/v1/activity", "history"), ("/v1/life/timeline", "facts")):
            result = await client.get(path)
            assert result.status_code == 200, result.text
            assert "私下附言" not in result.text and "蓝色的街角" not in result.text and two not in result.text
            yield next((f for f in result.json()[field] if f["activity_id"] == aid), None)
    async for row in world():
        assert row and row.get("video_items") == expected, row
    path = BILI + "/items/" + one
    assert len((await client.get(path, params={"activity_id": aid})).json()["history"]) == 2
    assert not (await client.get(path, params={"activity_id": "other"})).json()["history"]
    async with session_scope() as db:
        await db.execute(update(User).values(role="admin"))
    async for row in world():
        assert not row
    async with session_scope() as db:
        await db.execute(update(User).values(role="owner"))
    item = (await client.get(path)).json()["item"]
    assert (await client.post(path, json={"action": "remove", "revision": item["revision"]})).status_code == 200
    async for row in world():
        assert row and not row.get("video_items") and one not in str(row)
