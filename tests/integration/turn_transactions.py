"""Observe real request connections while the model or a plugin is blocked."""
from __future__ import annotations

from contextlib import asynccontextmanager
from contextvars import ContextVar

from sqlalchemy import event, text
from sqlalchemy.engine import Engine

from ling.infra import db


@asynccontextmanager
async def observe_wait(env):
    """Use a separate pool so observation never waits for the request to check in."""
    inspector = db.build_engine(env.settings, pool_size=1, max_overflow=0)
    watching = ContextVar("observing_request", default=False)
    seen: set[int] = set()
    held: set[int] = set()
    samples = []

    def ran(connection, *_):
        if watching.get() and connection.engine is not inspector.sync_engine:
            pid = connection.connection.driver_connection.get_server_pid()
            seen.add(pid)
            held.add(pid)

    def returned(conn, _):
        if conn is not None:
            held.discard(conn.driver_connection.get_server_pid())

    async def capture(phase):
        active = sorted(held)
        async with inspector.connect() as reader:
            rows = (await reader.execute(text(
                "SELECT pid, state, xact_start IS NOT NULL FROM pg_stat_activity "
                "WHERE pid = ANY(cast(:p AS integer[])) AND datname = current_database() ORDER BY pid"
            ), {"p": sorted(seen)})).all()
        print("turn_wait", phase, "held", active, "pg", rows)
        samples.append((phase, active, rows))

    event.listen(Engine, "before_cursor_execute", ran)
    event.listen(Engine, "checkin", returned)
    token = watching.set(True)
    try:
        yield capture
    finally:
        watching.reset(token)
        event.remove(Engine, "before_cursor_execute", ran)
        event.remove(Engine, "checkin", returned)
        await inspector.dispose()
    assert len(samples) >= 2
    for phase, active, rows in samples:
        assert rows and set(active) <= {pid for pid, _, _ in rows}, phase
        assert not any(open_tx for pid, _, open_tx in rows if pid in active), samples
        assert not active, samples
