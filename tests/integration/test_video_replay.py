"""Another visit may start a fresh pass without overwriting the last confirmed pass."""

from datetime import timedelta

from sqlalchemy import update

from ling.domains.consent.service import ConsentService
from ling.domains.media import library
from ling.infra.db import session_scope
from ling.infra.video_library import VideoObservation
from ling.kernel import video_sessions
from tests.integration.test_video_library import BILI, BV, SHORT, photos
from tests.integration.test_video_sessions import Playback


async def gallery(env, player):
    async with session_scope() as db:
        for scope in ("media.inbound", "media_upload"):
            await ConsentService(db).grant(subject_id=env.subject_id, scope=scope)
    response = await env.client.post(
        SHORT + "/local", data={"title": "傍晚", "authorized": "true"}, files=list(photos()),
    )
    item = response.json()["item_id"]
    await player.start("gallery", item, platform=SHORT)
    return item


async def test_replay_uses_a_separate_cursor_without_deleting_history(logged_in, monkeypatch):
    player = Playback(logged_in, monkeypatch)
    client = logged_in.client
    item = await gallery(logged_in, player)
    for revision in (0, 1):
        player.clock += timedelta(seconds=1)
        await player.advance(revision, "album", 1)
    assert (await player.advance(2, "finish")).state == "completed"
    await player.start("again", item, platform=SHORT, replay=True)
    player.clock += timedelta(seconds=1)
    await player.advance(0, "album", 1)
    detail = (await client.get(SHORT + "/items/" + item)).json()
    assert detail["item"]["progress"]["album"]["page"] == 2
    assert detail["item"]["can_continue"] is False
    assert [r["evidence"]["page"] for r in detail["history"]] == [1, 2, 1]
    await player.advance(1, "album", 1)
    assert [s["本次图片序号"] for s in player.seen] == [1, 2, 1, 2]
    row = await player.advance(2, "finish")
    assert row.state == "completed" and "蓝色的街角" not in str(row.checkpoint)


async def test_saved_archive_cannot_displace_new_content(logged_in, monkeypatch):
    player = Playback(logged_in, monkeypatch)
    actor, owner = player.settings.actor_id, logged_in.subject_id
    async with session_scope() as db:
        for index in range(10):
            work, _ = await library.add(
                db, actor, owner, library.Source("douyin", "album:" + str(index), f"晚景 {index}", "",
                                                {"kind": "album", "samples": 1}),
                action="save", message="",
            )
            if index < 9:
                work.last_seen_at = player.clock
                work.progress = {"album": {"kind": "album", "page": 1, "total": 1, "more": False}}
        last = work.id
    async with session_scope() as db:
        rows = await video_sessions.candidates(db, actor, owner, "douyin")
        assert [r["item"] for r in rows] == [last]


async def test_previous_authorization_cannot_supply_observations_for_a_new_choice(logged_in, monkeypatch):
    player = Playback(logged_in, monkeypatch)
    await gallery(logged_in, player)
    await player.advance(0, "album", 1)
    async with session_scope() as db:
        consent = ConsentService(db)
        await consent.revoke(subject_id=logged_in.subject_id, scope="media.inbound")
        await consent.grant(subject_id=logged_in.subject_id, scope="media.inbound")
    await player.advance(1, "album", 1)
    assert len(player.prompts) == 2
    assert "蓝色的街角" not in str(player.prompts[-1])


async def test_different_persona_never_receives_prior_impressions(logged_in, monkeypatch):
    player = Playback(logged_in, monkeypatch)
    (item,) = await player.enqueue([BV])
    await player.start("start", item)
    await player.advance(0, "frames", 1)
    await player.advance(1, "finish")
    assert "蓝色的街角" in str(player.prompts[1])
    async with session_scope() as db:
        await db.execute(update(VideoObservation).where(VideoObservation.item_id == item).values(persona_id="other"))
    await player.start("next", item)
    await player.advance(0, "finish")
    assert "蓝色的街角" not in str(player.prompts[-1])
    assert (await logged_in.client.get(BILI + "/items/" + item)).json()["history"]


async def test_multiple_saved_positions_preserve_each_other_and_match_only_the_invitation(logged_in, monkeypatch):
    import asyncio

    player = Playback(logged_in, monkeypatch)
    client = logged_in.client
    root = BILI + "/items"
    links = [BV + "?p=2&t=8", BV + "?p=2&t=4"]

    async def save(link):
        response = await client.post(root, json={"action": "save", "links": [link]})
        assert response.status_code == 200
        return response.json()["results"][0]
    first, other = await asyncio.gather(*(save(link) for link in links))
    assert first["item_id"] == other["item_id"] and first["changed"] and other["changed"]
    item = first["item_id"]
    assert not (await save(links[0]))["changed"]
    await player.enqueue([BV + "?p=2"])
    path = root + "/" + item
    original = (await client.get(path)).json()["item"]
    assert original["details"]["saved_starts"] == [4, 8]
    payload = {"request_id": "pinned", "item_id": item, "start_sec": 8}
    result = await client.post(BILI + "/sessions", json=payload)
    player.aid = result.json()["id"]
    assert (await client.post(BILI + "/sessions", json={**payload, "start_sec": 4})).status_code == 409
    await player.advance(0, "frames", 1)
    assert [c["从第几秒开始"] for c in player.prompts[0]["候选"]] == [8]
    assert player.seen == [{"本批画面位置（毫秒）": [8000, 10000]}]
    await player.advance(1, "finish")
    stale = {"action": "unsave", "start_sec": 8, "revision": original["revision"]}
    assert (await client.post(path, json=stale)).status_code == 409
    revision = (await client.get(path)).json()["item"]["revision"]
    result = await client.post(path, json={**stale, "revision": revision})
    remaining = result.json()["item"]
    assert remaining["saved"] and remaining["details"]["saved_starts"] == [4]
    assert (await client.post(BILI + "/sessions", json={**payload, "request_id": "gone"})).status_code == 409
    assert remaining["suggestions"][0]["state"] == "pending"
    assert remaining["progress"]["frames"]["seen_ms"] == [8000, 10000]


async def test_removing_a_position_cancels_old_queued_read(logged_in, monkeypatch):
    player = Playback(logged_in, monkeypatch)
    client = logged_in.client
    (item,) = await player.enqueue([BV + "?p=2&t=4"])
    await player.start("leave", item)
    await player.advance(0, "later", 1)
    await player.advance(1, "finish")
    path = BILI + "/items/" + item
    work = (await client.get(path)).json()["item"]
    assert work["details"]["saved_starts"] == [4]
    await player.start("retry", item)
    assert (await client.post(path, json={"action": "unsave", "start_sec": 4, "revision": work["revision"]})).status_code == 200
    row = await player.advance(0, "frames", 1)
    assert row.state == "cancelled" and player.downloads == [] and not player.seen
