"""Star map, detail, source and management operations have distinct response boundaries."""

from __future__ import annotations

import pytest
from sqlalchemy import select

from ling import worker
from ling.infra.db import session_scope
from ling.infra.models import MemoryEpisode, MemoryGist, MemoryGistBatch, Window
from tests.integration.conftest import TestEnv
from tests.integration.test_memory_gists import (
    GIST,
    RAW,
    TITLE,
    Router,
    consolidate,
    latest,
    submit,
)
from tests.integration.test_memory_policy import _new_session, _publish

pytestmark = pytest.mark.w0_web
BASE = "/v1/memory/gists"


async def test_sky_to_source_and_forget(logged_in: TestEnv, monkeypatch: pytest.MonkeyPatch) -> None:
    await consolidate(logged_in, monkeypatch)
    client = logged_in.client
    sky = await client.get("/v1/memory?view=library")
    assert sky.status_code == 200 and "no-store" in sky.headers["cache-control"]
    assert TITLE in sky.text and GIST not in sky.text and RAW not in sky.text
    graph = await client.get("/v1/memory/graph?part=events")
    assert TITLE in graph.text and RAW not in graph.text and GIST not in graph.text
    event_id = graph.json()["events"][0]["id"]
    graph_detail = await client.get(f"/v1/memory/graph/events/{event_id}")
    assert GIST in graph_detail.text and RAW not in graph_detail.text
    records = await client.get("/v1/memory?view=library&records=true")
    assert RAW in records.text
    item, = sky.json()["gists"]["items"]
    url = f"{BASE}/{item['id']}"
    detail = await client.get(url, params={"revision": 1})
    assert GIST in detail.text and RAW not in detail.text and detail.json()["source_count"] == 1
    source = await client.get(url + "/source/0?revision=1")
    assert "no-store" in source.headers["cache-control"]
    assert source.json()["text"] == RAW and source.json()["role"] == "user"
    assert (await client.get(url + "/source/1?revision=1")).status_code == 404
    edit = await client.post(url, json={"revision": 1, "action": "correct", "title": "雨后", "gist": "记得那排路灯。"})
    assert edit.status_code == 200, edit.text
    assert (await client.get(url + "?revision=1")).status_code == 409
    assert (await client.get(url + "/source/0?revision=1")).status_code == 409
    assert (await client.post(url, json={"revision": 1, "action": "remove"})).status_code == 409
    assert (await client.get(f"/v1/memory/graph/events/{event_id}")).status_code == 404
    assert (await client.get(url + "?revision=2")).json()["gist"] == "记得那排路灯。"
    change = {"revision": 2, "action": "forget", "position": 0}
    assert (await client.post(url, json=change)).status_code == 422
    preview = await client.post(url + "/impact", json=change)
    assert preview.status_code == 200 and "no-store" in preview.headers["cache-control"]
    assert RAW not in preview.text and preview.json()["events"] == 1 and preview.json()["turns"] == 1
    assert (await client.post(url, json={**change, "ticket": "0." + "a" * 64})).status_code == 422
    assert (await client.get(url + "/source/0?revision=2")).json()["text"] == RAW
    result = await client.post(url, json={**change, "ticket": preview.json()["ticket"]})
    assert result.status_code == 200, result.text
    assert (await client.get(url + "/source/0?revision=2")).status_code == 404
    assert (await client.get(BASE)).json()["total"] == 0
    async with session_scope() as session:
        for model in (MemoryGist, MemoryGistBatch, MemoryEpisode):
            assert not await session.scalar(select(model.id))


async def test_manual_history_and_removal(logged_in: TestEnv, monkeypatch: pytest.MonkeyPatch) -> None:
    client = logged_in.client
    window = await _new_session(logged_in)
    await submit(logged_in, window)
    assert (await client.get(BASE)).status_code == 404
    await _publish(logged_in, {"memory": {"gist_mode": "active"}})
    assert (await client.get(BASE)).json()["pending"] == 0

    async def queue(action: str) -> int:
        response = await client.post(BASE + "/refresh", json={"action": action})
        assert response.status_code == 200, response.text
        return response.json()["queued"]

    assert await queue("history") == 1
    assert await queue("history") == 0
    assert await queue("retry") == 0
    assert (await client.get(BASE)).json()["pending"] == 1
    monkeypatch.setattr(worker, "_MEMORY_ROUTER", Router())
    await worker.handle_memory_gist(await latest())
    item, = (await client.get(BASE)).json()["items"]
    url = f"{BASE}/{item['id']}"
    change = {"revision": 1, "action": "remove"}
    preview = (await client.post(url + "/impact", json=change)).json()
    assert not preview["stops_memory_use"] and preview["turns"] == 0
    assert (await client.post(url, json=change)).status_code == 422
    assert (await client.post(url, json={**change, "ticket": preview["ticket"]})).status_code == 200
    assert (await client.get(BASE)).json()["total"] == 0
    assert RAW in (await client.get("/v1/memory?view=library&records=true")).text
    assert await queue("history") == 0


async def test_binding_change_denies_all_reads(logged_in: TestEnv, monkeypatch: pytest.MonkeyPatch) -> None:
    window = await consolidate(logged_in, monkeypatch)
    client = logged_in.client
    item, = (await client.get(BASE)).json()["items"]
    url = f"{BASE}/{item['id']}"
    async with session_scope() as db:
        (await db.get_one(Window, window)).platform_account_ref = "another-account"
    assert (await client.get(BASE)).json()["total"] == 0
    assert (await client.get(url + "/source/0?revision=1")).status_code == 404
    assert (await client.post(url, json={"revision": 1, "action": "remove"})).status_code == 404


async def test_split_preserves_independent_titles_and_rejects_foreign_position(
    logged_in: TestEnv, monkeypatch: pytest.MonkeyPatch,
) -> None:
    await consolidate(logged_in, monkeypatch)
    client = logged_in.client
    item, = (await client.get(BASE)).json()["items"]
    url = f"{BASE}/{item['id']}"
    parts = [
        {"title": "绕路", "gist": "下班特地绕去旧书店附近。", "sources": [0]},
        {"title": "街上的光", "gist": "雨后能看见路灯倒影。", "sources": [1]},
    ]
    change = {"revision": 1, "action": "split", "pieces": parts}
    assert (await client.post(url, json=change)).status_code == 422
    assert (await client.get(BASE)).json()["items"] == [item]
    parts[1]["sources"] = [0]
    assert (await client.post(url, json=change)).status_code == 200
    assert (await client.get(url + "?revision=1")).status_code == 404
    assert (await client.post(url, json=change)).status_code == 404
    page = (await client.get(BASE)).json()
    assert {row["title"] for row in page["items"]} == {"绕路", "街上的光"}
    assert len({row["id"] for row in page["items"]}) == 2
    for row in page["items"]:
        assert row["id"] != item["id"]
        original = await client.get(f"{BASE}/{row['id']}/source/0?revision=2")
        assert original.json()["text"] == RAW
