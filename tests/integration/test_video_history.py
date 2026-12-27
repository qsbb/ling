"""Receipt-level, date-bounded history with deterministic cursors."""

from datetime import datetime, timedelta

from sqlalchemy import delete, update

from ling.domains.media import library
from ling.infra.db import session_scope
from ling.infra.models import User
from ling.infra.video_library import VideoItem
from tests.integration.test_video_library import BILI, BV, SHORT

AT = datetime.fromisoformat("2026-12-20T00:00:00+08:00")
START = AT.isoformat()
END = (AT + timedelta(days=1)).isoformat()
URL = BILI + "/history"


async def seed(env):
    ids = {}
    async with session_scope() as db:
        for label, subject in [
            ("own", env.subject_id), ("popular", env.subject_id), ("public", ""), ("elsewhere", "other"),
        ]:
            source = library.Source("bilibili", label, "街角_" + label, "画室", {
                "kind": "bilibili", "bvid": BV, "page": 2, "part_title": "上色",
            })
            item, _ = await library.add(db, env.settings.actor_id, subject, source, action="suggest", message="私下留言")
            ids[label] = item.id
            if label == "popular":
                item.details = {**item.details, "popular_page": 3}
                await library.add(db, env.settings.actor_id, subject, source, action="save", message="")
            await library.record(db, item, receipt_id=label, activity_id=label, at=AT, persona_id="p", evidence={
                "kind": "subtitles", "note": label, "digest": "internal", "ranges": [[0, 2]], "total": 8,
                "count": 2, "start_sec": 0, "last_sec": 2, "more": True,
            })
            if label == "own":
                for offset, ms in [(-1, 0), (86400, 2000)]:
                    await library.record(
                        db, item, receipt_id="frame" + str(ms), activity_id="art",
                        at=AT + timedelta(seconds=offset), persona_id="p", evidence={
                            "kind": "frames", "digest": "internal", "samples_ms": [0, 2000, 4000],
                            "seen_ms": [ms], "more": True, "note": "新画面" + str(ms),
                        },
                    )
    return ids


async def test_history_uses_one_receipt_for_all_filters_and_local_day(logged_in):
    client = logged_in.client
    ids = await seed(logged_in)
    params = {"start": START, "end": END, "kind": "frames", "q": BV}
    assert (await client.get(URL, params=params)).json()["items"] == []
    params["kind"] = "subtitles"
    response = await client.get(URL, params=params)
    assert response.status_code == 200 and response.headers["Cache-Control"] == "private, no-store"
    assert {v["id"] for v in response.json()["items"]} == {"own", "public", "popular"}
    assert not any(word in response.text for word in ["elsewhere", "internal", "私下留言", "新画面"])
    for source, label in [("owner", "own"), ("autonomous", "public"), ("popular", "popular")]:
        got = await client.get(URL, params={**params, "source": source, "q": "上色"})
        row, = got.json()["items"]
        assert row["item_id"] == ids[label] and row["evidence"]["note"] == label
    assert (await client.get(URL, params={"q": "%"})).json()["items"] == []
    assert (await client.get(URL, params={"start": END, "end": START})).status_code == 422
    assert (await client.get(URL, params={"start": "2026-12-20T00:00:00"})).status_code == 422
    assert (await client.get(SHORT + "/history")).json()["items"] == []
    item = (await client.get(BILI + "/items/" + ids["own"])).json()["item"]
    assert item["latest"]["evidence"]["seen_ms"] == [2000] and item["progress"]["frames"]["seen_ms"] == [0, 2000]
    assert "samples_ms" not in str(item) and "digest" not in str(item)


async def test_history_paging_retention_and_owner_scope(logged_in):
    ids = await seed(logged_in)
    client = logged_in.client
    parts = {"limit": 2}
    result = []
    for _ in range(3):
        page = (await client.get(URL, params=parts)).json()
        result.extend(v["id"] for v in page["items"])
        if page["next"]:
            parts["before"] = page["next"]
    assert result == ["frame2000", "public", "popular", "own", "frame0"]
    assert (await client.get(URL, params={"before": "elsewhere"})).status_code == 409
    async with session_scope() as db:
        await db.execute(delete(VideoItem).where(VideoItem.id == ids["own"]))
    assert (await client.get(URL, params=parts)).status_code == 409
    assert [v["id"] for v in (await client.get(URL)).json()["items"]] == ["public", "popular"]
    async with session_scope() as db:
        await db.execute(update(User).values(role="admin"))
    assert (await client.get(URL)).status_code == 403
