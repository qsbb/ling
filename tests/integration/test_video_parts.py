"""A selection and its evidence must refer to the exact part the owner supplied."""

import asyncio
import json
from contextlib import asynccontextmanager
from dataclasses import replace

from ling.api.routes import media_feed
from ling.domains.world import bili_watch
from ling.domains.world.bili_video import (
    SubtitleCue,
    SubtitleTrack,
    VideoInfo,
    VideoPage,
    VideoRef,
    VideoStats,
)
from ling.models.router import StreamOutcome
from ling.ports.model import ModelChunk

BV = "BV1AAAAAAAAA"
URL = f"https://www.bilibili.com/video/{BV}"


async def test_select_distinguishes_parts_and_subtitle_start(logged_in, monkeypatch):
    reads = []
    seen = []
    limits = []

    @asynccontextmanager
    async def timer(seconds):
        limits.append(seconds)
        try:
            async with asyncio.timeout(seconds):
                yield
        finally:
            limits.pop()

    monkeypatch.setattr(media_feed, "timeout", timer)

    class Provider:
        async def view(self, video_id=None, *, aid=None):
            assert video_id == BV or aid == 123
            return VideoInfo(
                BV, 123, "街角", "样例", "", "", 70, 0,
                (VideoPage(1, 11, "构图", 30), VideoPage(2, 22, "调色", 40)),
                VideoStats(0, 0, 0, 0, 0, 0, 0),
            )

        async def resolve_short_link(self, ref):
            assert ref.short_code == "Abc"
            return VideoRef(aid=123, page=2)

        async def subtitles(self, video_id, cid):
            assert limits == [bili_watch.WATCH_TIMEOUT_SECONDS]
            reads.append((video_id, cid))
            return SubtitleTrack("zh", (SubtitleCue(0, "开场"), SubtitleCue(12, "开始调色")))

    @asynccontextmanager
    async def provider():
        yield Provider()

    async def decide(config, *, profile, messages, **kwargs):
        assert not limits or min(limits) >= config.model_timeout(profile)
        seen[:] = json.loads(messages[-1].content)
        choice = seen[-1]["video_id"]
        yield ModelChunk(delta=choice), StreamOutcome()
        yield ModelChunk(done=True), StreamOutcome(text=choice)

    app = logged_in.app
    monkeypatch.setattr(app.state, "settings", replace(logged_in.settings, bili_watch_enabled=True))
    monkeypatch.setattr(bili_watch, "_open_client", provider)
    monkeypatch.setattr(app.state.router, "stream", decide)
    endpoint = "/v1/media/feed/select"
    post = logged_in.client.post
    payload = {"videos": [BV, URL + "?p=1", URL + "?p=2", URL + "?p=2&t=12"]}
    result = (await post(endpoint, json=payload)).json()
    assert reads == [(BV, 22)]
    assert [v["video_id"] for v in seen] == [BV, BV + "?p=2", BV + "?p=2&t=12"]
    assert "调色" in seen[-1]["title"]
    assert result["receipt"]["excerpt"] == "开始调色"
    assert result["receipt"]["video_id"] == result["selected_video_id"] == BV + "?p=2&t=12"

    mixed = await post(endpoint, json={
        "videos": ["b23.tv/Abc", URL + "?p=2", "av123?p=2", URL + "?p=3", "非链接",
                   URL + "?p=0", URL + "?p=2&t=40"], "preview": True,
    })
    assert mixed.status_code == 200
    assert [v["candidate"]["video_id"] for v in mixed.json()["candidates"]] == [BV + "?p=2"]
    assert [v["line"] for v in mixed.json()["issues"]] == [4, 5, 6, 7]
    assert reads == [(BV, 22)]
    invalid = await post(endpoint, json={"videos": [URL + "?p=9"]})
    assert invalid.json()["state"] == "metadata_unavailable" and reads == [(BV, 22)]
    assert (await post(endpoint, json={"videos": ["bad"]})).status_code == 422
