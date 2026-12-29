"""Progressive star-map and keyset paging with subject- and revision-bound reads."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta

import pytest
from sqlalchemy import select

from ling import worker
from ling.infra.db import session_scope
from ling.infra.models import MemoryGist
from tests.integration.test_memory_gist_library import BASE
from tests.integration.test_memory_gist_periods import _two_batches
from tests.integration.test_memory_gists import GIST, RAW, Router, consolidate

pytestmark = pytest.mark.w0_web
GRAPH = "/v1/memory/graph"


async def test_visible_theme_revalidates_all_constituents(logged_in, monkeypatch):
    router = Router()
    _, task = await _two_batches(logged_in, router, monkeypatch)
    title, impression = "夜路上的事", "那阵子对方时常提到夜色。"
    router.result = {"memories": [{
        "kind": "impression", "title": title, "gist": impression, "refs": ["e0", "e1"],
    }]}
    monkeypatch.setattr(worker, "_MEMORY_ROUTER", router)
    client = logged_in.client
    before = (await client.get(GRAPH, params={"part": "events"})).json()
    await worker.handle_memory_gist(task)
    stale = await client.get(GRAPH, params={"part": "themes", "snapshot": before["snapshot"]})
    assert stale.status_code == 200 and stale.json()["themes"] == []
    events = await client.get(GRAPH, params={"part": "events", "limit": 1})
    assert events.json()["total_events"] == 2 and events.json()["has_more"]
    assert title not in events.text
    listing = await client.get(GRAPH, params={"part": "themes"})
    assert title in listing.text and impression not in listing.text
    theme, = listing.json()["themes"]
    assert len(theme["event_ids"]) == 2 and theme["summary_origin"] == "period_gist"
    assert events.json()["events"][0]["id"] in theme["event_ids"]
    combined = (await client.get(GRAPH)).json()
    assert not combined["unclustered_event_ids"] and combined["total_themes"] == 1
    url = f"{GRAPH}/themes/{theme['id']}"
    detail = await client.get(url)
    assert detail.status_code == 200 and "no-store" in detail.headers["cache-control"]
    assert impression in detail.text and GIST not in detail.text and RAW not in detail.text
    assert [e["id"] for e in detail.json()["events"]] == theme["event_ids"]
    assert all("experience" not in e and not e["sources"] for e in detail.json()["events"])
    newest = (datetime.now(UTC) - timedelta(days=2)).isoformat()
    assert (await client.get(url, params={"from_at": newest})).status_code == 404
    assert not (await client.get(GRAPH, params={"part": "themes", "from_at": newest})).json()["themes"]
    first, second = theme["event_ids"]
    incident = await client.get(f"{GRAPH}/events/{first}")
    assert GIST in incident.text and RAW not in incident.text
    data = incident.json()["experience"]
    assert data["precision"] == "day" and data["actions"] == ["open"]
    assert data["mentioned_at"] == data["when"]["from"] and len(data["mentioned_at"]) == 10
    change = await client.post(f"{BASE}/{data['id']}", json={"action": "mute", "revision": data["revision"]})
    assert change.status_code == 200
    assert (await client.get(url)).status_code == 404 and title not in (await client.get(GRAPH)).text
    assert (await client.get(f"{GRAPH}/events/{second}")).status_code == 200


async def test_date_and_query_cursor_is_stable_across_mutation(logged_in, monkeypatch):
    await consolidate(logged_in, monkeypatch)
    start = datetime.now(UTC) - timedelta(days=3)
    async with session_scope() as db:
        base = (await db.scalars(select(MemoryGist))).one()
        base.mentioned_at = start
        for name in ("A", "B", "C"):
            db.add(MemoryGist(
                id=f"gist_{name}", batch_id=base.batch_id, title=f"周末散步 {name}", gist="那天聊到路灯。",
                mentioned_at=start + timedelta(days=1), evidence=base.evidence,
            ))
    client = logged_in.client
    query = {"q": "散步", "from": start.isoformat(), "to": (start + timedelta(days=2)).isoformat(), "limit": 1}
    first = (await client.get(BASE, params=query)).json()
    assert first["total"] == 3 and first["items"][0]["id"] == "gist_A"
    cursor = first["next_cursor"]
    assert cursor and RAW not in cursor and "gist_A" not in cursor and "散步" not in cursor
    for extra in ({"q": "周末"}, {"from": start.date().isoformat()}, {"offset": 1}, {"cursor": cursor + "!"}):
        assert (await client.get(BASE, params={**query, "cursor": cursor, **extra})).status_code == 422
    assert (await client.get(BASE, params={**query, "from": query["to"]})).status_code == 422
    async with session_scope() as db:
        row = await db.get_one(MemoryGist, "gist_C")
        db.add(MemoryGist(
            id="gist_new", batch_id=row.batch_id, title="傍晚散步", gist="去了河边。",
            mentioned_at=start + timedelta(hours=25), evidence=row.evidence,
        ))
        await db.delete(await db.get_one(MemoryGist, "gist_A"))
    second = (await client.get(BASE, params={**query, "cursor": cursor})).json()
    assert [r["id"] for r in second["items"]] == ["gist_B"]
    third = (await client.get(BASE, params={**query, "cursor": second["next_cursor"]})).json()
    assert [r["id"] for r in third["items"]] == ["gist_C"] and not third["has_more"]
    assert third["next_cursor"] is None
    assert not (await client.get(BASE, params={**query, "to": (start + timedelta(days=1)).isoformat()})).json()["items"]


async def test_star_index_uses_same_browsing_cutoff_and_current_revisions(logged_in, monkeypatch):
    await consolidate(logged_in, monkeypatch)
    client = logged_in.client
    initial = (await client.get(GRAPH, params={"part": "events"})).json()
    event, = initial["events"]
    async with session_scope() as db:
        base = (await db.scalars(select(MemoryGist))).one()
        db.add(MemoryGist(
            id="gist_later", batch_id=base.batch_id, title="新补记的行程", gist="去了河边。",
            mentioned_at=base.mentioned_at - timedelta(days=1), evidence=base.evidence,
        ))
    params = {"part": "themes", "atlas": True}
    view = await client.get(GRAPH, params={**params, "snapshot": initial["snapshot"]})
    assert "no-store" in view.headers["cache-control"] and GIST not in view.text and RAW not in view.text
    assert view.json()["points"] == [[event["id"], event["occurred_start"], event["summary"]]]
    assert len((await client.get(GRAPH, params=params)).json()["points"]) == 2
    data = (await client.get(f"{GRAPH}/events/{event['id']}")).json()["experience"]
    response = await client.post(f"{BASE}/{data['id']}", json={"action": "mute", "revision": data["revision"]})
    assert response.status_code == 200
    old = await client.get(GRAPH, params={**params, "snapshot": initial["snapshot"]})
    assert event["id"] not in old.text
