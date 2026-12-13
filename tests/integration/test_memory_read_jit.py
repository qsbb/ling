"""Observe PostgreSQL's JIT switch on the actual memory queries and after the response."""

from __future__ import annotations

import pytest
from fastapi import FastAPI
from sqlalchemy import event, text
from sqlalchemy.ext.asyncio import async_sessionmaker

from ling.api import deps
from ling.infra import db
from ling.infra.models import MemoryRow, utcnow
from tests.integration.conftest import TestEnv

pytestmark = pytest.mark.w0_web


async def test_memory_reads_disable_jit_only_for_their_own_transaction(
    logged_in: TestEnv, monkeypatch: pytest.MonkeyPatch,
) -> None:
    async with db.session_scope() as session:
        engine = (await session.connection()).engine
        at = utcnow()
        for key in ("apple", "pear"):
            session.add(MemoryRow(
                id=key, subject_id=logged_in.subject_id, kind="assertion", text=f"orchard {key}",
                origin="user_statement", visibility="subject_private", valid_from=at,
            ))

    # Pin only this app's HTTP dependency. Background jobs (including ASR)
    # must keep taking independent connections from the regular session pool.
    async with engine.connect() as connection:
        factory = async_sessionmaker(connection, expire_on_commit=False)

        async def request_session():
            async with factory.begin() as session:
                yield session

        assert isinstance(logged_in.app, FastAPI)
        monkeypatch.setitem(logged_in.app.dependency_overrides, deps.get_session, request_session)
        probe = "SELECT pg_backend_pid(), current_setting('jit')"
        pid, initial = (await connection.exec_driver_sql(probe)).one()
        async with db.session_scope() as worker:
            assert await worker.scalar(text("SELECT pg_backend_pid()")) != pid
        # Provide a positive control even if the test server defaults to off.
        await connection.exec_driver_sql("SET jit = on")
        await connection.commit()
        observed = []
        fragment = ""

        def capture(conn, cursor, statement, parameters, context, many):
            if fragment and fragment in statement:
                observed.append(tuple(conn.exec_driver_sql(probe).one()))

        async def request(url, marker, expected="off", method="GET", status=200):
            nonlocal fragment
            observed.clear()
            fragment = marker
            response = await logged_in.client.request(method, url, json={} if method == "POST" else None)
            fragment = ""
            assert response.status_code == status, response.text
            assert observed and set(observed) == {(pid, expected)}, (url, observed)
            assert not connection.in_transaction()
            # This must be a new transaction on the SAME server process.
            assert tuple((await connection.exec_driver_sql(probe)).one()) == (pid, "on")
            await connection.commit()
            return response.json()

        event.listen(connection.sync_connection, "before_cursor_execute", capture)
        try:
            graph = "/v1/memory/graph"
            built = await request(graph + "/rebuild", "INSERT INTO memory_graph_events", "on", "POST")
            assert built["themes"] == 1
            page = await request(graph, "WITH scoped_event_links")
            await request(graph + "?part=events", "WITH scoped_event_links")
            await request(graph + "?part=themes", "WITH theme_members")
            await request(graph + "/events/" + page["events"][0]["id"], "FROM memory_graph_events")
            await request(graph + "/themes/" + page["themes"][0]["id"], "FROM memory_graph_themes")
            await request(graph + "/events/missing", "FROM memory_graph_events", status=404)
            await request("/v1/memory", "FROM memories")
            await request("/v1/memory?view=library", "WITH library_matches")
            await request("/v1/dashboard?scope=details", "FROM memories")
            await request("/v1/core-memory", "FROM core_memories", "on")
        finally:
            event.remove(connection.sync_connection, "before_cursor_execute", capture)
            await connection.rollback()
            await connection.execute(text("SELECT set_config('jit', :value, false)"), {"value": initial})
            await connection.commit()
