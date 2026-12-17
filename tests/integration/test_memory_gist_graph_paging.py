"""Star map page numbers and the separately loaded themes use one authorized listing."""

from __future__ import annotations

from datetime import timedelta

import pytest

from ling import worker
from ling.infra.db import session_scope
from ling.infra.models import MemoryGist
from tests.integration.conftest import TestEnv
from tests.integration.test_memory_gist_library import BASE
from tests.integration.test_memory_gist_paging import first_page
from tests.integration.test_memory_gist_views import GRAPH
from tests.integration.test_memory_gists import Router, latest, submit
from tests.integration.test_memory_policy import _new_session

pytestmark = pytest.mark.w0_web


async def test_graph_paging_holds_backfill_across_numbered_pages(
    logged_in: TestEnv, monkeypatch: pytest.MonkeyPatch,
) -> None:
    cursor = await first_page(logged_in, monkeypatch)
    client = logged_in.client
    first = (await client.get(GRAPH, params={"limit": 1, "part": "events"})).json()
    assert first["total_events"] == 2 and first["has_more"]
    stamp = first["snapshot"]
    assert stamp and first["events"][0]["id"] not in stamp
    async with session_scope() as db:
        last = await db.get_one(MemoryGist, "last")
        db.add(MemoryGist(
            id="backfill", batch_id=last.batch_id, title="新加入的旧事", gist="也聊过一起看电影。",
            mentioned_at=last.mentioned_at + timedelta(days=1), evidence=last.evidence,
        ))

    async def page(offset: int, **options):
        response = await client.get(GRAPH, params={"limit": 1, "part": "events", "offset": offset, **options})
        assert response.status_code == 200
        return response.json()

    second = await page(1, snapshot=stamp)
    assert second["total_events"] == 2 and not second["has_more"]
    assert second["events"][0]["id"].startswith("last-r")
    assert (await page(0, snapshot=stamp))["events"] == first["events"]
    refreshed = await page(1)
    assert refreshed["total_events"] == 3 and refreshed["events"][0]["id"].startswith("backfill-r")
    for invalid in ({"snapshot": stamp + "!"}, {"snapshot": cursor}, {"snapshot": stamp, "from_at": "2000-01-01"}):
        assert (await client.get(GRAPH, params=invalid)).status_code == 422
    assert (await client.get(BASE, params={"cursor": stamp})).status_code == 422
    assert (await client.get(GRAPH, params={"snapshot": stamp, "part": "themes"})).status_code == 200


async def test_forgetting_one_source_expires_both_continuations(
    logged_in: TestEnv, monkeypatch: pytest.MonkeyPatch,
) -> None:
    await first_page(logged_in, monkeypatch)
    other = await _new_session(logged_in)
    await submit(logged_in, other)
    monkeypatch.setattr(worker, "_MEMORY_ROUTER", Router())
    await worker.handle_memory_gist(await latest())
    client = logged_in.client
    listing = (await client.get(BASE, params={"limit": 1})).json()
    assert listing["total"] == 3
    graph = (await client.get(GRAPH, params={"part": "events", "limit": 1})).json()
    current = listing["items"][0]
    url = f"{BASE}/{current['id']}"
    revision = {"revision": current["revision"]}
    assert (await client.get(url, params=revision)).status_code == 200
    plan = {"action": "forget", "position": 0, **revision}
    ticket = (await client.post(url + "/impact", json=plan)).json()["ticket"]
    assert (await client.post(url, json={**plan, "ticket": ticket})).status_code == 200
    assert (await client.get(BASE, params={"cursor": listing["next_cursor"]})).status_code == 422
    for part in ("events", "themes"):
        stale = await client.get(GRAPH, params={"part": part, "snapshot": graph["snapshot"]})
        assert stale.status_code == 422 and current["title"] not in stale.text
    assert (await client.get(url, params=revision)).status_code == 404
    fresh = (await client.get(GRAPH)).json()
    assert fresh["total_events"] == 2
    assert any(row["id"].startswith("last-r") for row in fresh["events"])


@pytest.mark.parametrize("nested", [False, True])
async def test_only_committed_experiences_join_a_listing(
    logged_in: TestEnv, monkeypatch: pytest.MonkeyPatch, nested: bool,
) -> None:
    import asyncio
    from contextlib import nullcontext

    await first_page(logged_in, monkeypatch)
    client = logged_in.client
    async with session_scope() as writer:
        last = await writer.get_one(MemoryGist, "last")
        async with writer.begin_nested() if nested else nullcontext():
            writer.add(MemoryGist(
                id="uncommitted", batch_id=last.batch_id, title="补回的雨夜", gist="后来还一起撑过伞。",
                mentioned_at=last.mentioned_at + timedelta(days=1), evidence=last.evidence,
            ))
            await writer.flush()
            # Reading the first page must not wait for consolidation to commit.
            async with asyncio.timeout(10):
                listing = (await client.get(BASE, params={"limit": 1})).json()
                graph = (await client.get(GRAPH, params={"part": "events", "limit": 1})).json()
            assert listing["total"] == graph["total_events"] == 2
    fresh = (await client.get(BASE)).json()
    assert fresh["total"] == 3 and fresh["items"][1]["id"] == "uncommitted"
    current = (await client.get(GRAPH, params={"limit": 1, "offset": 1})).json()
    assert current["total_events"] == 3 and current["events"][0]["summary"] == "补回的雨夜"
    continued = (await client.get(BASE, params={"cursor": listing["next_cursor"]})).json()
    following = (await client.get(GRAPH, params={
        "snapshot": graph["snapshot"], "part": "events", "limit": 1, "offset": 1,
    })).json()
    assert continued["total"] == following["total_events"] == 2
    assert [row["id"] for row in continued["items"]] == ["last"]
    assert following["events"][0]["id"].startswith("last-r")
