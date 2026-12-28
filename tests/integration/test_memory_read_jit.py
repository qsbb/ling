"""Observe PostgreSQL's JIT switch on the actual memory queries and after the response."""

from __future__ import annotations

import pytest
from fastapi import FastAPI
from sqlalchemy import event, text
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.ext.asyncio import async_sessionmaker

from ling.api import deps
from ling.infra import db
from ling.infra.models import MemoryRow, utcnow
from ling.kernel.context import ContextCompiler
from tests.integration.conftest import TestEnv
from tests.integration.test_memory_context_recall import _memory, _window

pytestmark = pytest.mark.w0_web


@pytest.mark.parametrize(("initial", "fail"), [("on", False), ("off", False), ("on", True)])
async def test_automatic_recall_only_disables_jit_in_its_own_transaction(
    logged_in: TestEnv, initial: str, fail: bool,
) -> None:
    window = await _window(logged_in)
    async with db.session_scope() as seed:
        seed.add(_memory(logged_in, "orchard", "我把青梨放在了厨房"))

    # Hold the caller's connection. The sole other connection must be reused
    # for the probe after the retrieval transaction commits or rolls back.
    engine = db.build_engine(logged_in.settings, pool_size=2, max_overflow=0)
    probe = "SELECT pg_backend_pid(), current_setting('jit')"
    observed = []

    def capture(conn, cursor, statement, parameters, context, many):
        if "FROM memories " in statement and "memories.updated_at DESC" in statement:
            observed.append(tuple(conn.exec_driver_sql(probe).one()))
            if fail:
                raise SQLAlchemyError("abort recall")

    try:
        async with async_sessionmaker(engine).begin() as caller:
            await caller.execute(text("SET LOCAL jit = on"))
            outer = tuple((await caller.execute(text(probe))).one())
            async with engine.begin() as setup:
                await setup.execute(text("SELECT set_config('jit', :value, false)"), {"value": initial})
                pid, old = (await setup.exec_driver_sql(probe)).one()
                assert pid != outer[0] and old == initial

            event.listen(engine.sync_engine, "before_cursor_execute", capture)
            try:
                # Test the connection state here. Deadline cancellation has its own test.
                compiler = ContextCompiler(caller, recall_timeout_seconds=30)
                args = dict(subject_id=logged_in.subject_id, window_id=window)
                skipped = await compiler.compile(**args, user_text="嗯。")
                assert skipped.meta["memory_recall_skipped"] == "low_information" and not observed
                result = await compiler.compile(**args, user_text="青梨放在哪里了？")
            finally:
                event.remove(engine.sync_engine, "before_cursor_execute", capture)

            assert not result.meta.get("recall_budget_tripped"), result.meta.get("recall_ms")
            assert observed and set(observed) == {(pid, "off")}
            if fail:
                assert result.meta["recall_error"] == "SQLAlchemyError" and not result.memory_ids
            else:
                assert result.memory_ids == ["orchard"]
            assert tuple((await caller.execute(text(probe))).one()) == outer
            async with engine.begin() as reused:
                assert tuple((await reused.exec_driver_sql(probe)).one()) == (pid, initial)
    finally:
        await engine.dispose()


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
