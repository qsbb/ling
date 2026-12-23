"""Dashboard reads never establish a relationship, even on the first visit."""
from __future__ import annotations

import re
from contextvars import ContextVar
from datetime import datetime
from time import perf_counter

from sqlalchemy import event, select
from sqlalchemy.engine import Engine

from ling.infra.db import session_scope
from ling.infra.models import RelationshipEvent, RelationshipState

_WRITE = re.compile(r"\b(INSERT INTO|UPDATE |DELETE FROM|MERGE INTO)", re.IGNORECASE)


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
    writes = [s for s in statements if _WRITE.search(s)]
    assert await _rows() == before, writes
    assert not writes
    assert all(s["status"] == "empty" and s["data"] is None for s in sections)


async def test_only_a_trusted_event_establishes_a_projection_and_zero_is_real(logged_in):
    client = logged_in.client

    async def post_and_check(kind: str, origin: str, scores: tuple[float, float] | None):
        prior_states, prior_events = await _rows()
        posted = await client.post("/v1/relationship/events", json={
            "kind": kind, "origin": origin, "source_event_ids": ["input-1"],
        })
        assert posted.status_code == 200, posted.text
        rows = await _rows()
        states, events = rows
        assert len(events) == len(prior_events) + 1
        assert {e.id for e in events} - {e.id for e in prior_events} == {posted.json()["event_id"]}
        assert len(states) == int(scores is not None)
        if origin == "model_inference":
            assert states == prior_states
        if states:
            state = states[0]
            assert state.subject_id == logged_in.subject_id
            assert state.last_interaction_at is not None
            assert (state.familiarity, state.trust) == scores
            if prior_states:
                assert state.id == prior_states[0].id
                if origin == "user_statement":
                    assert state.last_interaction_at > prior_states[0].last_interaction_at
        for params in ({"scope": "details"}, {}):
            body, statements = await measured(client, **params)
            assert not [s for s in statements if _WRITE.search(s)]
            section = body["sections"]["relationship"]
            if scores is None:
                assert section["status"] == "empty" and section["data"] is None
            else:
                assert section["status"] == "ok"
                data = section["data"]
                last = datetime.fromisoformat(data["last_interaction_at"])
                assert last == states[0].last_interaction_at
                assert (data["familiarity"], data["trust"]) == scores
            assert await _rows() == rows

    await post_and_check("warmth", "model_inference", None)
    await post_and_check("boundary", "user_statement", (0.0, 0.0))
    await post_and_check("warmth", "user_statement", (0.0, 0.0))

    # 已升级的账号可能有历史分数。保留该值能识别仪表盘写死零或事件清零。
    legacy = (0.8, -0.25)
    async with session_scope() as session:
        existing = (await session.scalars(select(RelationshipState))).one()
        existing.familiarity, existing.trust = legacy
    await post_and_check("warmth", "user_statement", legacy)
    await post_and_check("warmth", "model_inference", legacy)
