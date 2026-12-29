"""Opt-in first-page HTTP/PostgreSQL workload. Only the guarded local ling_test fixture."""

from __future__ import annotations

import hashlib
import json
import os
from collections import Counter
from time import perf_counter

import pytest
from sqlalchemy import event, text

from ling.domains.memory import graph
from ling.infra.db import session_scope
from ling.infra.models import Window
from tests.integration.conftest import TestEnv

pytestmark = [
    pytest.mark.w0_web,
    pytest.mark.skipif(os.getenv("LING_RUN_GRAPH_SCALE") != "1", reason="opt-in synthetic graph scale"),
]

# Stable timestamps, and ties in every pair. Some rows are no longer eligible
# despite existing in the graph projection. A mix of account-bound imports,
# unlinked assertions, episodes and wrong/revoked accounts exercises live gates.
_SEED = [
    """INSERT INTO messages (id,window_id,role,text,attempt,state,sequence,origin,created_at,memory_hidden_at)
       SELECT 'msg'||i,'window-s','user','synthetic',1,'completed',i,'user_statement','2025-01-01',
           CASE WHEN i%127=0 THEN now() END FROM generate_series(3,9999,3) i""",
    """INSERT INTO subjects (id,display_name,proof_level,created_at,updated_at)
       SELECT 's'||i,'synthetic','admin',now(),now() FROM generate_series(1,1299) i""",
    """INSERT INTO actor_accounts (id,connector_instance,external_account_id,subject_id,proof,
                                   consent_revision,created_at,updated_at,revoked_at)
       SELECT 'a'||i,'test',i::text,CASE WHEN i<2 THEN :sid ELSE 's'||i END,
         'proven',0,now(),now(),CASE WHEN i=1 THEN now() END FROM generate_series(0,1299) i ORDER BY i DESC""",
    """INSERT INTO memories (id,subject_id,kind,text,origin,visibility,source_visibility,confidence,
          source_event_ids,valid_from,valid_until,retracted,archived_at,retention_days,consent_revision,
          created_at,updated_at,import_key,import_source,source_account)
       SELECT 'm'||i,:sid,'assertion','合成星图 备份方案 '||i,'user_statement','subject_private',
          'subject_private',0.9,'[]','2025-01-01'::timestamptz+(i/2)*interval '1 minute',
          CASE WHEN i%101=0 THEN '2020-01-01'::timestamptz END,i%103=0,
          CASE WHEN i%107=0 THEN now() END,365,0,'2025-01-01','2025-01-01',
          CASE WHEN i%3<>0 THEN 'imp'||i END,
          json_build_object('owner_qq',CASE WHEN i%97=0 THEN '1' ELSE '0' END),
          CASE WHEN i%97=0 THEN 'test:1' ELSE 'test:0' END
       FROM generate_series(1,28879) i""",
    """INSERT INTO memory_entities (memory_id,entity_id,record_type)
       SELECT 'm'||i,'entity'||j,'memory' FROM generate_series(1,28879) i
       CROSS JOIN generate_series(1,3) j WHERE j<3 OR i<=5390""",
    """INSERT INTO memory_episodes (id,subject_id,window_id,summary,origin,visibility,source_event_ids,
                                    occurred_at,consent_revision,archived_at,created_at,updated_at)
       SELECT 'p'||i,:sid,'window-s','合成星图 备份方案 '||i,'user_statement','subject_private','[]',
          '2025-01-01'::timestamptz+(i/2)*interval '1 minute',0,CASE WHEN i%109=0 THEN now() END,
          '2025-01-01','2025-01-01' FROM generate_series(5,10000,5) i""",
    """UPDATE memories SET source_message_id='msg'||i,source_window_id='window-s'
       FROM generate_series(3,9999,3) i WHERE id='m'||i""",
    """UPDATE memory_episodes SET source_message_id='msg'||i
       FROM generate_series(15,9999,15) i WHERE id='p'||i""",
    """INSERT INTO memory_graph_events (id,subject_id,summary,visibility,source_visibility,occurred_start,
                                        occurred_end,dedupe_key,state,created_at,updated_at)
       SELECT 'e'||i,:sid,'stale projection','subject_private','subject_private',
          '2025-01-01'::timestamptz+(i/2)*interval '1 minute',
          '2025-01-01'::timestamptz+(i/2)*interval '1 minute',i::text,
          CASE WHEN i%113=0 THEN 'invalidated' ELSE 'active' END,'2025-01-01','2025-01-01'
       FROM generate_series(1,10000) i""",
    """INSERT INTO memory_graph_event_sources (event_id,source_kind,source_id,position)
       SELECT 'e'||i,CASE WHEN i%5=0 THEN 'episode' ELSE 'memory' END,
           (CASE WHEN i%5=0 THEN 'p' ELSE 'm' END)||i,0 FROM generate_series(1,10000) i""",
    """INSERT INTO memory_graph_event_sources (event_id,source_kind,source_id,position)
       SELECT 'e'||i,'memory','m'||i,1 FROM generate_series(50,10000,50) i""",
    """INSERT INTO memory_graph_themes (id,subject_id,summary,visibility,source_visibility,period_start,
                                       period_end,dedupe_key,created_at,updated_at)
       SELECT 't'||i,:sid,'stale topic','subject_private','subject_private','2025-01-01',
          '2025-02-01',i::text,'2025-01-01','2025-01-01' FROM generate_series(0,99) i""",
    """INSERT INTO memory_graph_theme_members (theme_id,event_id,position)
       SELECT 't'||((i-1)/50),'e'||i,(i-1)%50 FROM generate_series(1,5000) i""",
]


async def test_graph_first_page_with_global_themes(logged_in: TestEnv, monkeypatch: pytest.MonkeyPatch) -> None:
    async with session_scope() as session:
        session.add(Window(id="window-s", actor_id="actor_ling", persona_id="persona_ling",
                           subject_id=logged_in.subject_id))
        await session.flush()
        for command in _SEED:
            await session.execute(text(command), {"sid": logged_in.subject_id})
        for table in ("messages", "subjects", "actor_accounts", "memories", "memory_episodes", "memory_entities",
                      "memory_graph_events", "memory_graph_event_sources", "memory_graph_themes",
                      "memory_graph_theme_members"):
            await session.execute(text(f"ANALYZE {table}"))
        connection = await session.connection()
        engine = connection.engine.sync_engine

    durations: Counter[str] = Counter()
    captures = {}

    def label(sql: str) -> str | None:
        if not (sql.startswith("SELECT") or sql.startswith("WITH")):
            return None
        if sql.startswith("WITH theme_members"):
            return "theme live summaries"
        if "memory_graph_event_sources" in sql and "memories" in sql:
            return "select"
        for token, name in (("memory_graph_theme_members", "theme links"), ("memory_graph_themes", "themes"),
                            ("memory_graph_event_sources", "source links"), ("memory_graph_events", "event rows"),
                            ("FROM memories", "memory gate"), ("FROM memory_episodes", "episode gate")):
            if token in sql:
                return name
        return None

    def before(conn, cursor, statement, parameters, context, many):  # noqa: ANN001, ANN202
        context._graph_bench_start = perf_counter()

    def after(conn, cursor, statement, parameters, context, many):  # noqa: ANN001, ANN202
        key = label(statement)
        if key:
            durations[key] += (perf_counter() - context._graph_bench_start) * 1000
            captures.setdefault(key, (statement, parameters))

    for name in ("_event_payload", "_topic_terms", "_event_summary"):
        original = getattr(graph, name)

        def timed(*args, _fn=original, _name=name, **kwargs):  # noqa: ANN002, ANN003, ANN202
            start = perf_counter()
            try:
                return _fn(*args, **kwargs)
            finally:
                durations[_name] += (perf_counter() - start) * 1000

        monkeypatch.setattr(graph, name, timed)

    event.listen(engine, "before_cursor_execute", before)
    event.listen(engine, "after_cursor_execute", after)
    try:
        for offset in (0, 0, 0, 0, 99999):
            durations.clear()
            start = perf_counter()
            response = await logged_in.client.get("/v1/memory/graph", params={"limit": 100, "offset": offset})
            elapsed = (perf_counter() - start) * 1000
            assert response.status_code == 200
            body = response.json()
            digest = hashlib.sha256(json.dumps(body, sort_keys=True).encode()).hexdigest()
            print("GRAPH-SCALE", offset, round(elapsed, 1), {k: round(v, 1) for k, v in durations.items()},
                  body["total_events"], body["total_themes"], digest)
            assert digest == (
                "fcf41397e69feeec80ae33aa47a704727674d4f9c180e7c31397035969ed1fda" if offset else
                "d13c37c84530ef977a1a9b7177aa360bd941bb0221e020b56616c24f2d5f2628"
            ), "Full HTTP payload must match the v0.1.8 synthetic fixture."
            assert len(body["events"]) == (0 if offset else 100)
            assert body["total_themes"] == 100
            assert all("stale" not in t["summary"] for t in body["events"] + body["themes"])
    finally:
        event.remove(engine, "before_cursor_execute", before)
        event.remove(engine, "after_cursor_execute", after)
    if os.getenv("LING_GRAPH_EXPLAIN") == "1":
        async with session_scope() as session:
            conn = await session.connection()
            for key, (sql, params) in captures.items():
                result = await conn.exec_driver_sql("EXPLAIN (ANALYZE, BUFFERS, TIMING OFF, FORMAT TEXT) " + sql, params)
                print("GRAPH-PLAN", key, *(row[0] for row in result), sep="\n")

    start = perf_counter()
    atlas = await logged_in.client.get("/v1/memory/graph", params={"part": "themes", "atlas": True})
    elapsed = (perf_counter() - start) * 1000
    assert atlas.status_code == 200
    points = atlas.json()["points"]
    assert len(points) == len({point[0] for point in points}) == body["total_events"]
    assert all(len(point) == 3 and "stale" not in point[2] for point in points)
    assert atlas.json()["themes"] == body["themes"]
    print("GRAPH-ATLAS", round(elapsed, 1), len(points), len(atlas.content))

    # A negative control: the account-pair optimization cannot remove thousands
    # of account lookups from a graph that has neither imports nor themes.
    async with session_scope() as session:
        await session.execute(text("DELETE FROM memory_graph_themes"))
        await session.execute(text("UPDATE memories SET import_key=NULL WHERE import_key IS NOT NULL"))
        await session.execute(text("ANALYZE memories"))
    for _ in range(4):
        start = perf_counter()
        response = await logged_in.client.get("/v1/memory/graph", params={"limit": 100, "offset": 0})
        elapsed = (perf_counter() - start) * 1000
        body = response.json()
        print("GRAPH-CONTROL", round(elapsed, 1), body["total_events"])
        assert response.status_code == 200 and len(body["events"]) == 100 and not body["themes"]
