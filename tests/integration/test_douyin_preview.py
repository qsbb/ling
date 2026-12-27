"""Browser-only official previews remain separate from the role's observations."""

import pytest
from sqlalchemy import delete, update

from ling.domains.world import douyin_player
from ling.infra.db import session_scope
from ling.infra.models import User
from ling.infra.video_library import VideoItem
from tests.integration.test_video_library import SHORT, photos

VIDEO = "7312345678901234567"
LONG = f"https://www.douyin.com/video/{VIDEO}"


async def _save(client, link=LONG):
    result = await client.post(SHORT + "/items", json={"links": [link], "action": "save"})
    assert result.status_code == 200
    return result.json()["results"][0]["item_id"]


async def test_only_explicit_preview_uses_provider_and_it_creates_no_progress(logged_in, monkeypatch):
    client = logged_in.client
    calls = []

    async def preview(key):
        calls.append(key)
        return douyin_player.Preview(VIDEO, "海边的光", 720, 1280)

    monkeypatch.setattr(douyin_player, "preview", preview)
    item = await _save(client)
    note = await _save(client, "https://www.douyin.com/note/123")
    path = SHORT + "/items/" + item
    album = (await client.post(SHORT + "/local", data={"title": "海边", "authorized": "true"},
                               files=photos())).json()["item_id"]
    for mode, expected in [("feed", [item, note, album]), ("local", [album]), ("links", [item, note])]:
        page = await client.get(SHORT + "/items", params={"view": mode})
        assert {i["id"] for i in page.json()["items"]} == set(expected)
    assert (await client.post(SHORT + "/items/" + album + "/preview")).status_code == 404
    assert (await client.post(SHORT + "/items/" + note + "/preview")).status_code == 422
    before = (await client.get(path)).json()
    assert (await client.post(path + "/preview", headers={"Origin": "https://other.example"})).status_code == 403
    assert not calls
    player = await client.post(path + "/preview")
    assert player.headers["Cache-Control"] == "private, no-store"
    assert player.json() == {"title": "海边的光", "video_id": VIDEO, "width": 720, "height": 1280}
    assert (await client.get(path)).json() == before and not before["history"]
    assert [row["id"] for row in (await client.get(SHORT)).json()["pending"]] == [album]
    async with session_scope() as db:
        await db.execute(update(User).values(role="admin"))
    assert (await client.post(path + "/preview")).status_code == 403
    assert calls == ["video:" + VIDEO]


@pytest.mark.parametrize("case", ["remove", "role", "unavailable"])
async def test_expired_or_unavailable_preview_is_not_returned(logged_in, monkeypatch, case):
    client = logged_in.client
    item = await _save(client, "https://v.douyin.com/code/")

    async def preview(key):
        assert key == "short:code"
        if case == "unavailable":
            raise douyin_player.Unavailable("该节目暂不可用")
        async with session_scope() as db:
            if case == "remove":
                await db.execute(delete(VideoItem).where(VideoItem.id == item))
            else:
                await db.execute(update(User).values(role="admin"))
        return douyin_player.Preview(VIDEO, "不应传给浏览器的标题", 720, 1280)

    monkeypatch.setattr(douyin_player, "preview", preview)
    response = await client.post(SHORT + "/items/" + item + "/preview")
    assert response.status_code == (503 if case == "unavailable" else 404)
    assert "不应传给" not in response.text
