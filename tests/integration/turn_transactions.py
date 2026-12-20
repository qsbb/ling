"""Observe real request connections while the model or a plugin is blocked."""
from __future__ import annotations

import asyncio
from contextlib import asynccontextmanager
from contextvars import ContextVar
from dataclasses import dataclass, field
from unittest.mock import patch

from sqlalchemy import event, text
from sqlalchemy.engine import Engine

from ling.infra import db


@dataclass
class _StopRead:
    """One independent control read, including the check-in of its own loans."""

    done: asyncio.Event = field(default_factory=asyncio.Event)
    returned: bool = False


@asynccontextmanager
async def observe_wait(env):
    """Use a separate pool so observation never waits for the request to check in."""
    inspector = db.build_engine(env.settings, pool_size=1, max_overflow=0)
    watching = ContextVar("observing_request", default=False)
    seen: set[int] = set()
    held: dict[int, _StopRead | None] = {}
    polls: dict[asyncio.Task, _StopRead] = {}
    samples = []
    control = env.app.state.turn_control
    read_stop = control.is_stop_requested

    async def observe_stop(*args, **kwargs):
        # The stop watcher inherits the request context. Attribute only its
        # own checkout, never a loan inherited or held by another task.
        task = asyncio.current_task()
        poll = polls[task] = _StopRead()
        try:
            return await read_stop(*args, **kwargs)
        finally:
            del polls[task]
            poll.returned = all(owner is not poll for owner in held.values())
            poll.done.set()

    def checkout(conn, *_):
        if watching.get():
            pid = conn.driver_connection.get_server_pid()
            seen.add(pid)
            held[pid] = polls.get(asyncio.current_task())

    def ran(connection, *_):
        if watching.get() and connection.engine is not inspector.sync_engine:
            # A connection already checked out before observation still counts.
            pid = connection.connection.driver_connection.get_server_pid()
            seen.add(pid)
            held.setdefault(pid, None)

    def returned(conn, _):
        if conn is not None:
            held.pop(conn.driver_connection.get_server_pid(), None)

    async def capture(phase):
        # Freeze ownership at the boundary. A subsequent check-in, a reused
        # PID, or an idle PostgreSQL sample cannot clear a request loan.
        snapshot = held.copy()
        pause = watching.set(False)
        try:
            async with inspector.connect() as reader:
                rows = (await reader.execute(text(
                    "SELECT pid, state, xact_start IS NOT NULL FROM pg_stat_activity "
                    "WHERE pid = ANY(cast(:p AS integer[])) AND datname = current_database() ORDER BY pid"
                ), {"p": sorted(seen)})).all()
        finally:
            watching.reset(pause)

        active, returned_polls = [], []
        for pid, poll in snapshot.items():
            if poll is not None:
                # The provider remains blocked. A poll must finish without
                # needing it to resume and must return the original checkout.
                try:
                    async with asyncio.timeout(5):
                        await poll.done.wait()
                except TimeoutError:
                    # Keep it in the final assertion even if a provider would
                    # otherwise catch the timeout and continue.
                    active.append(pid)
                    continue
                if poll.returned:
                    returned_polls.append(pid)
                    continue
            active.append(pid)
        print("turn_wait", phase, "held", active, "checked-in polls", returned_polls, "pg", rows)
        samples.append((phase, active, rows))

    event.listen(Engine, "checkout", checkout)
    event.listen(Engine, "before_cursor_execute", ran)
    event.listen(Engine, "checkin", returned)
    token = watching.set(True)
    try:
        with patch.object(control, "is_stop_requested", observe_stop):
            yield capture
    finally:
        watching.reset(token)
        event.remove(Engine, "checkout", checkout)
        event.remove(Engine, "before_cursor_execute", ran)
        event.remove(Engine, "checkin", returned)
        await inspector.dispose()
    assert len(samples) >= 2
    for phase, active, rows in samples:
        assert rows and set(active) <= {pid for pid, _, _ in rows}, phase
        assert not any(open_tx for pid, _, open_tx in rows if pid in active), samples
        assert not active, samples
