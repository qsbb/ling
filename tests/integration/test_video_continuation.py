"""A new visit continues after the last batch before filling earlier holes."""

from contextlib import asynccontextmanager
from datetime import timedelta

from ling.domains.world import bili_watch
from ling.domains.world.bili_video import SubtitleCue, SubtitleTrack
from tests.integration.test_video_library import BILI, BV
from tests.integration.test_video_sessions import Playback


async def test_continue_after_a_late_frame_invite_then_choose_to_fill_an_old_gap(logged_in, monkeypatch):
    player = Playback(logged_in, monkeypatch)
    item, = await player.enqueue([BV + "?p=2&t=2"])
    await player.start("watch", item)
    await player.advance(0, "frames", 1)
    assert player.seen[-1]["本批画面位置（毫秒）"] == [2000, 4000, 6000, 8000]
    await player.advance(1, "finish")
    player.clock += timedelta(days=1)
    await player.start("tomorrow", item)
    await player.advance(0, "frames", 1)
    assert player.seen[-1]["本批画面位置（毫秒）"] == [10000]
    row = (await logged_in.client.get(BILI)).json()["recent"][0]
    assert row["progress"]["frames"]["earlier_sec"] == 0 and "next_sec" not in row["progress"]["frames"]
    await player.advance(1, "frames", 1)
    assert player.prompts[-1]["候选"][0]["可补看（秒）"] == {"frames": 0}
    assert player.seen[-1]["本批画面位置（毫秒）"] == [0]
    done = (await logged_in.client.get(BILI)).json()["recent"][0]
    assert done["progress"]["frames"]["more"] is False


async def test_cross_day_subtitles_resume_at_next_cue_and_scope_the_earlier_gap(logged_in, monkeypatch):
    player = Playback(logged_in, monkeypatch)
    item, = await player.enqueue([BV + "?p=2&t=12"])
    original = bili_watch._open_client

    async def captions(video_id, cid):
        assert (video_id, cid) == (BV, 22)
        return SubtitleTrack("zh", tuple(SubtitleCue(i + .25, f"灯光第{i}句") for i in range(60)))

    @asynccontextmanager
    async def provider():
        async with original() as client:
            client.subtitles = captions
            yield client

    monkeypatch.setattr(bili_watch, "_open_client", provider)
    await player.start("watch", item)
    await player.advance(0, "subtitles", 1)
    await player.advance(1, "finish")
    player.clock += timedelta(days=1)
    await player.start("tomorrow", item)
    await player.advance(0, "subtitles", 1)
    assert player.seen[-1]["字幕"].startswith("灯光第52句")
    row = (await logged_in.client.get(BILI)).json()["recent"][0]
    assert row["progress"]["subtitles"]["earlier_sec"] == .25
    assert "adjacent" not in str(row)
    await player.advance(1, "finish")
    # An explicit bookmark at 12 must not silently jump to the gap at 0.
    await logged_in.client.post(BILI + "/items", json={"action": "save", "links": [BV + "?p=2&t=12"]})
    result = await logged_in.client.post(BILI + "/sessions", json={
        "request_id": "exact", "item_id": item, "start_sec": 12,
    })
    player.aid = result.json()["id"]
    await player.advance(0, "finish")
    assert "subtitles" not in player.prompts[-1]["候选"][0]["可选动作"]
    await player.start("earlier", item)
    await player.advance(0, "subtitles", 1)
    assert player.seen[-1]["字幕"].startswith("灯光第0句") and player.seen[-1]["字幕"].endswith("灯光第11句")
    row = (await logged_in.client.get(BILI)).json()["recent"][0]
    assert row["progress"]["subtitles"]["ranges"] == [[0, 60]] and not row["progress"]["subtitles"]["more"]
