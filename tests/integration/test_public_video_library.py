"""Public search projections must not read owner-only notes or trust a deleted source."""

from datetime import timedelta

import pytest
from sqlalchemy import select

from ling.domains.media import library
from ling.infra.db import session_scope
from ling.infra.video_library import VideoItem
from tests.integration import test_independent_public_search as public
from tests.integration.test_activity_boundaries import _seed_day
from tests.integration.test_independent_reading import FINISH, OPEN, VIDEO, Loop
from tests.integration.test_video_library import BILI

SEARCH = {**public.PUBLIC, "source": "bilibili"}


async def next_loop(env, monkeypatch, ids, segment):
    async def same_day():
        return {**ids, "work": ids[segment]}

    monkeypatch.setattr(public, "_seed_day", same_day)
    loop = Loop(env, await public.activity(env), monkeypatch)
    await loop.run(0, SEARCH)
    return loop


async def test_new_activity_continues_independent_frames_without_owner_material(logged_in, monkeypatch):
    ids = await _seed_day()
    first = await next_loop(logged_in, monkeypatch, ids, "work")
    assert (await logged_in.client.get(BILI)).json()["recent"] == []
    await first.run(1, OPEN)
    await first.run(2, FINISH)
    entry = (await logged_in.client.get(BILI)).json()["recent"][0]
    assert entry["origin"] == "autonomous" and entry["details"]["part_title"] == "曲目"
    assert entry["progress"]["frames"]["seen_ms"] == [0, 2000, 4000, 6000]
    assert "digest" not in str(entry) and "标题声称" not in str(entry)
    async with session_scope() as db:
        item = await db.get_one(VideoItem, entry["id"])
        assert item.subject_id == ""
        await library.add(
            db, item.actor_id, logged_in.subject_id,
            library.Source("bilibili", item.source_key, "私人视频标题", "私人署名", item.details),
            action="suggest", message="不允许公开的邀请",
        )
    second = await next_loop(logged_in, monkeypatch, ids, "lunch")
    second.now += timedelta(days=1)
    row = await second.run(1, OPEN)
    assert second.materials == [{"外部视频采样帧位置（毫秒）": [8000, 10000]}]
    assert all(s not in str(second.decisions) for s in ("私人视频标题", "不允许公开的邀请", "私人署名"))
    await second.run(2, FINISH)
    result = (await logged_in.client.get(BILI + "/items/" + entry["id"])).json()
    assert result["item"]["progress"]["frames"]["seen_ms"] == list(range(0, 12000, 2000))
    assert [h["activity_id"] for h in result["history"]] == [row.id, first.aid]
    assert not result["item"]["suggestions"]
    detail = (await logged_in.client.get(BILI)).json()["pending"][0]
    assert detail["origin"] == "owner" and detail["progress"] == {}


@pytest.mark.parametrize("action", ["hide", "remove"])
async def test_source_withdrawn_while_reopening_never_reappears(logged_in, monkeypatch, action):
    ids = await _seed_day()
    loop = await next_loop(logged_in, monkeypatch, ids, "work")
    await loop.run(1, OPEN)
    entry = (await logged_in.client.get(BILI)).json()["recent"][0]
    original = loop.stream

    async def interrupt(*args, **kw):
        async for chunk in original(*args, **kw):
            if kw.get("profile") == "perception.video":
                result = await logged_in.client.post(BILI + "/items/" + entry["id"], json={
                    "action": action, "revision": entry["revision"],
                })
                assert result.status_code == 200
            yield chunk

    monkeypatch.setattr(loop, "stream", interrupt)
    await loop.run(2, OPEN)
    assert loop.fetches.count(("mp4", VIDEO)) == 2
    assert (await logged_in.client.get(BILI)).json()["recent"] == []
    history = (await logged_in.client.get("/v1/activity")).json()["history"]
    view = next(v for v in history if v["activity_id"] == loop.aid)
    assert not view.get("video_items")
    assert not any(r.get("reading", {}).get("tracked") for r in view["checkpoint"].get("public_searches", []))
    async with session_scope() as db:
        only = await db.scalar(select(VideoItem))
        if action == "remove":
            assert only is None
        else:
            assert only.hidden and only.progress["frames"]["seen_ms"] == [0, 2000, 4000, 6000]
