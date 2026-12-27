"""Video shelf owner API, isolated PostgreSQL and synthetic visual material."""

import asyncio
import shutil
import subprocess
from contextlib import asynccontextmanager
from dataclasses import replace
from io import BytesIO

import pytest
from PIL import Image
from sqlalchemy import select, update

from ling.domains.memory.purge import request_purge
from ling.domains.world import bili_watch
from ling.domains.world.bili_video import (
    BiliVideoClient,
    VideoInfo,
    VideoPage,
    VideoStats,
)
from ling.infra.db import session_scope
from ling.infra.models import User
from ling.infra.video_library import VideoItem, VideoSamples, VideoSuggestion

ROOT = "/v1/media/videos/"
BILI, SHORT = ROOT + "bilibili", ROOT + "douyin"
BV, OTHER = "BV1AAAAAAAAA", "BV1BBBBBBBBB"


def mock_catalog(env, monkeypatch):
    calls = []

    class Fake:
        async def view(self, video_id):
            calls.append(video_id)
            return VideoInfo(
                video_id, 123 if video_id == BV else 456, "街角" if video_id == BV else "山间",
                "画室", "介绍", "绘画", 70, 0,
                (VideoPage(1, 11, "构图", 30), VideoPage(2, 22, "调色", 40)),
                VideoStats(0, 0, 0, 0, 0, 0, 0), ("调色",),
            )

    @asynccontextmanager
    async def provider():
        yield Fake()

    monkeypatch.setattr(env.app.state, "settings", replace(env.settings, bili_watch_enabled=True))
    monkeypatch.setattr(bili_watch, "_open_client", provider)
    return calls


async def test_previews_are_read_only_and_submissions_match_verified_parts(logged_in, monkeypatch):
    client = logged_in.client
    assert (await client.post(BILI + "/resolve", json={"links": [BV]})).status_code == 403
    calls = mock_catalog(logged_in, monkeypatch)
    initial = await client.get(BILI)
    assert initial.status_code == 200 and initial.json()["pending"] == []
    assert "no-store" in initial.headers["cache-control"] and not calls
    links = [BV, BV + "?p=2", BV + "?p=2&t=12", "bad", BV + "?p=4"]
    result = await client.post(BILI + "/resolve", json={"links": links})
    assert result.status_code == 200, result.text
    preview = result.json()["results"]
    assert calls == [BV]
    assert preview[0]["parts"][1]["cid"] == 22
    assert preview[2]["start_sec"] == 12 and preview[3]["issue"] and preview[4]["issue"]
    assert [p["cid"] for p in preview[4]["parts"]] == [11, 22]
    assert preview[4]["title"] == "街角" and "page" not in preview[4]["details"]
    assert (await client.get(BILI + "/items")).json()["items"] == []

    changed = await client.post(BILI + "/items", json={
        "links": [BV], "expected_cids": [22], "action": "suggest",
    })
    assert changed.json()["results"][0]["issue"]
    payload = {"links": links, "action": "suggest", "message": "看看蓝色"}
    first, second = await asyncio.gather(*[client.post(BILI + "/items", json=payload) for _ in range(2)])
    assert first.status_code == second.status_code == 200
    assert sorted([r.json()["results"][0]["changed"] for r in (first, second)]) == [False, True]
    items = (await client.get(BILI)).json()["pending"]
    assert len(items) == 2 and not any(item["last_seen_at"] for item in items)
    item = next(v for v in items if v["details"]["page"] == 2)
    assert [p["start_sec"] for p in item["suggestions"]] == [0, 12]
    path = BILI + "/items/" + item["id"]
    marked = await client.post(path, json={"revision": item["revision"], "action": "favorite"})
    assert marked.json()["item"]["favorite"]
    assert (await client.post(path, json={"revision": item["revision"], "action": "remove"})).status_code == 409
    pick = item["suggestions"][0]["id"]
    pulled = await client.post(path, json={
        "revision": marked.json()["item"]["revision"], "action": "withdraw", "suggestion_id": pick,
    })
    assert [p["start_sec"] for p in pulled.json()["item"]["suggestions"]] == [12]
    assert (await client.get(path)).json()["history"] == []
    filtered = (await client.get(BILI + "/items", params={"q": "调色", "view": "favorite"})).json()
    assert [r["id"] for r in filtered["items"]] == [item["id"]]
    assert (await client.get(BILI + "/items?view=continue")).json()["items"] == []
    page = (await client.get(BILI + "/items?limit=1")).json()
    next_page = (await client.get(BILI + "/items?limit=1&before=" + page["next"])).json()
    assert next_page["items"][0]["id"] != page["items"][0]["id"] and not next_page["next"]


async def test_douyin_is_link_only_and_filters_untrusted_urls(logged_in):
    client = logged_in.client
    links = ["https://www.douyin.com/video/123?track=private", "文字 https://v.douyin.com/a2_T-c/ 示例",
             "www.douyin.com/note/11", "https://www.douyin.com/?modal_id=123",
             "https://douyin.com.bad/video/123", "https://bad@v.douyin.com/abc/",
             "https://v.douyin.com/x/y", "https://douyin.com/video/1 https://douyin.com/video/2"]
    tested = (await client.post(SHORT + "/resolve", json={"links": links})).json()
    assert [bool(v["issue"]) for v in tested["results"]] == [False] * 4 + [True] * 4
    assert "private" not in str(tested)
    assert (await client.post(SHORT + "/items", json={"links": links, "action": "suggest"})).status_code == 422
    added = await client.post(SHORT + "/items", json={"links": links, "action": "save"})
    assert added.status_code == 200
    assert len((await client.get(SHORT + "/items?view=saved")).json()["items"]) == 3
    state = (await client.get(SHORT)).json()
    assert not state["capabilities"]["search"] and not state["pending"] and not state["recent"]


def photos():
    for color in ("red", "green"):
        buf = BytesIO()
        Image.new("RGB", (48, 64), color).save(buf, format="PNG")
        yield ("files", ("img.png", buf.getvalue(), "image/png"))


async def test_owner_only_album_samples_and_purge(logged_in):
    client = logged_in.client
    upload = SHORT + "/local"
    data = {"title": "窗外", "authorized": "false"}
    assert (await client.post(upload, data=data, files=list(photos()))).status_code == 403
    data["authorized"] = "true"
    added = await client.post(upload, data=data, files=list(photos()))
    assert added.status_code == 200, added.text
    key = added.json()["item_id"]
    thumb = upload + "/" + key
    sample = await client.get(thumb + "/1")
    assert sample.status_code == 200 and sample.content[:2] == b"\xff\xd8"
    assert "no-store" in sample.headers["cache-control"]
    assert (await client.get(thumb + "/0")).status_code == 404
    assert (await client.get(thumb + "/3")).status_code == 404
    async with session_scope() as db:
        await db.execute(update(User).values(role="admin"))
    for path in (SHORT, SHORT + "/items", SHORT + "/items/" + key, thumb + "/1"):
        assert (await client.get(path)).status_code == 403
    assert (await client.post(upload, data=data, files=list(photos()))).status_code == 403
    async with session_scope() as db:
        await request_purge(db, subject_id=logged_in.subject_id)
    async with session_scope() as db:
        for model in (VideoItem, VideoSuggestion, VideoSamples):
            assert not await db.scalar(select(model))


@pytest.mark.skipif(not shutil.which("ffmpeg"), reason="needs ffmpeg")
async def test_local_clip_keeps_the_sampled_positions_and_no_original(logged_in, tmp_path, monkeypatch):
    which = shutil.which
    monkeypatch.setattr(shutil, "which", lambda name: None if name == "ffprobe" else which(name))
    clip = tmp_path / "clip.mp4"
    subprocess.run(["ffmpeg", "-loglevel", "error", "-f", "lavfi", "-i", "color=red:s=64x96:d=10",
                    "-c:v", "mpeg4", str(clip)], check=True)
    response = await logged_in.client.post(SHORT + "/local", data={"title": "示例", "authorized": "true"},
                                           files={"files": ("clip.mp4", clip.read_bytes(), "video/mp4")})
    assert response.status_code == 200, response.text
    async with session_scope() as db:
        sample = await db.get(VideoSamples, response.json()["item_id"])
        assert sample.positions_ms == [0, 2000, 4000, 6000, 8000]
        assert len(sample.frames) == 5 and all(frame[:2] == b"\xff\xd8" for frame in sample.frames)
    detail = await logged_in.client.get(SHORT + "/items/" + response.json()["item_id"])
    assert detail.json()["item"]["local_points_ms"] == [0, 2000, 4000, 6000, 8000]
    assert detail.json()["item"]["can_continue"] and not detail.json()["history"]


async def test_discover_respects_search_independently_of_watch(logged_in, monkeypatch):
    client = logged_in.client
    calls = []

    async def page(self, **args):
        calls.append(args)
        return [{"url": "https://www.bilibili.com/video/" + BV, "title": "街角"}] * 2, True

    monkeypatch.setattr(BiliVideoClient, "discover", page)
    body = {"source": "search", "query": "雨景", "page": 2}
    for enabled in (False, True):
        draft = await client.put("/v1/settings/draft", json={
            "dialogue": {"tools_enabled": True, "bilibili_search_enabled": enabled},
        })
        assert draft.status_code == 200, draft.text
        published = await client.post("/v1/settings/publish", json={"revision": draft.json()["revision"]})
        assert published.status_code == 200, published.text
        result = await client.post(BILI + "/discover", json=body)
        if enabled:
            assert result.status_code == 200 and len(result.json()["items"]) == 1
            assert result.json()["next"] == 3 and calls == [{"query": "雨景", "page": 2, "related": ""}]
        else:
            assert result.status_code == 403 and not calls
    assert (await client.post(BILI + "/resolve", json={"links": [BV]})).status_code == 403


async def test_materials_stop_before_a_reordered_episode_and_offer_explicit_reselection(logged_in, monkeypatch):
    from tests.unit.test_bili_video import _BV, _DM, _PLAYER, _BiliMock

    client = logged_in.client
    monkeypatch.setattr(logged_in.app.state, "settings", replace(logged_in.settings, bili_watch_enabled=True))
    mocks = []

    @asynccontextmanager
    async def provider():
        mock = _BiliMock()
        mocks.append(mock)
        async with mock.client as http:
            yield http

    monkeypatch.setattr(bili_watch, "_open_client", provider)
    body = {"links": [_BV + "?p=2"], "expected_cid": 101}
    changed = await client.post(BILI + "/materials", json=body)
    assert changed.status_code == 409 and "分集已变更" in changed.text
    assert not any(r.url.path in {_PLAYER, _DM} for r in mocks[-1].requests)
    current = await client.post(BILI + "/materials", json={**body, "expected_cid": 202})
    assert current.status_code == 200 and current.json()["subtitles"][0]["text"] == "开头"
    invalid = {"links": [_BV + "?p=2&t=120"]}
    line = (await client.post(BILI + "/resolve", json=invalid)).json()["results"][0]
    assert line["issue"] and line["parts"][1]["cid"] == 202 and "page" not in line["details"]
    added = await client.post(BILI + "/items", json={**invalid, "action": "suggest"})
    assert added.json()["results"][0]["issue"]
    assert not (await client.get(BILI + "/items")).json()["items"]
