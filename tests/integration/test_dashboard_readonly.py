"""Dashboard reads never establish a relationship, even on the first visit."""
from __future__ import annotations

import re
from contextvars import ContextVar
from time import perf_counter

from sqlalchemy import event, select
from sqlalchemy.engine import Engine

from ling.infra.db import session_scope
from ling.infra.models import RelationshipEvent, RelationshipState


async def _rows():
    async with session_scope() as session:
        return tuple([
            (await session.execute(select(table.__table__).order_by(table.id))).all()
            for table in (RelationshipState, RelationshipEvent)
        ])


async def measured(client, **query):
    statements = []
    recording = ContextVar("dashboard_sql", default=False)

    def capture(connection, cursor, statement, *_):
        if recording.get():
            statements.append(" ".join(statement.split()))

    event.listen(Engine, "before_cursor_execute", capture)
    token = recording.set(True)
    try:
        start = perf_counter()
        response = await client.get("/v1/dashboard", params=query)
        elapsed_ms = (perf_counter() - start) * 1000
    finally:
        recording.reset(token)
        event.remove(Engine, "before_cursor_execute", capture)
    assert response.status_code == 200, response.text
    body = response.json()
    tables = [
        match[1] if (match := re.search(r"\bFROM (\w+)", sql)) else sql[:35] for sql in statements
    ]
    print("dashboard", query, len(statements), "sql", len(response.content), "bytes",
          round(elapsed_ms, 2), "ms", tables)
    assert "auth_sessions" in tables
    return body, statements


async def test_repeated_dashboard_reads_never_initialize_business_state(logged_in):
    client = logged_in.client
    before = await _rows()
    assert before == ([], [])
    sections, statements = [], []
    for _ in range(2):
        for scope in ("core", "details", "all"):
            body, sql = await measured(client, scope=scope)
            statements.extend(sql)
            if scope != "core":
                sections.append(body["sections"]["relationship"])
    writes = [s for s in statements if re.search(r"\b(INSERT INTO|UPDATE |DELETE FROM|MERGE INTO)", s)]
    assert await _rows() == before, writes
    assert not writes
    assert all(s["status"] == "empty" and s["data"] is None for s in sections)


async def test_only_a_trusted_event_establishes_a_projection_and_zero_is_real(logged_in):
    client = logged_in.client
    for kind, origin, status in (
        ("warmth", "model_inference", "empty"),
        ("boundary", "user_statement", "ok"),
        ("warmth", "user_statement", "ok"),
    ):
        prior_states, prior_events = await _rows()
        posted = await client.post("/v1/relationship/events", json={
            "kind": kind, "origin": origin, "source_event_ids": ["input-1"],
        })
        assert posted.status_code == 200, posted.text
        rows = await _rows()
        states, events = rows
        assert len(events) == len(prior_events) + 1
        assert len(states) == int(status == "ok")
        if states:
            assert states[0].subject_id == logged_in.subject_id
            if prior_states:
                assert states[0].id == prior_states[0].id
        for params in ({"scope": "details"}, {}):
            body, _ = await measured(client, **params)
            section = body["sections"]["relationship"]
            assert section["status"] == status
            if status == "ok":
                data = section["data"]
                assert data["last_interaction_at"]
                assert (data["familiarity"], data["trust"]) == (
                    (0.0, 0.0) if kind == "boundary" else (0.02, 0.01)
                )
            assert await _rows() == rows
