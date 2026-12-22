"""An empty relationship is a read projection, never a persisted event."""
from __future__ import annotations

from tests.integration.test_dashboard_readonly import _rows


async def test_reading_relationship_before_dashboard_keeps_the_first_write_for_an_event(logged_in):
    client = logged_in.client
    for _ in range(2):
        response = await client.get("/v1/relationship")
        assert response.status_code == 200
        body = response.json()
        assert body["familiarity"] == body["trust"] == 0.0
        assert body["boundaries"] == body["recent_events"] == []
        assert body["last_interaction_at"] is None and body["external_hint"]
        assert await _rows() == ([], [])
        assert body["has_record"] is False
        sections = (await client.get("/v1/dashboard?scope=details")).json()["sections"]
        assert sections["relationship"]["status"] == "empty"
    written = await client.post("/v1/relationship/events", json={
        "kind": "conflict", "source_event_ids": ["request-boundary"],
    })
    assert written.status_code == 200
    before = await _rows()
    assert len(before[0]) == len(before[1]) == 1
    body = (await client.get("/v1/relationship")).json()
    assert body["has_record"] is True and body["last_interaction_at"]
    assert body["trust"] == body["familiarity"] == 0.0
    assert body["recent_events"][0]["kind"] == "conflict"
    sections = (await client.get("/v1/dashboard?scope=details")).json()["sections"]
    assert sections["relationship"]["data"]["trust"] == body["trust"]
    assert await _rows() == before
