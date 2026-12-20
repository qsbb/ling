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
async def observe_wait(env, *, expected_phases=None):
    """Use a separate pool so observation never waits for the request to check in."""
    inspector = db.build_engine(env.settings, pool_size=1, max_overflow=0)
    watching = ContextVar("observing_request", default=False)
    seen: set[int] = set()
    # Keep the actual DBAPI loan until check-in, including during invalidation.
    held: dict[object, tuple[int, _StopRead | None]] = {}
    invalidating: dict[object, object] = {}
    discarded: set[int] = set()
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
            poll.returned = all(owner is not poll for _, owner in held.values())
            poll.done.set()

    def checkout(conn, *_):
        if watching.get():
            pid = conn.driver_connection.get_server_pid()
            seen.add(pid)
            discarded.discard(pid)
            held[conn] = pid, polls.get(asyncio.current_task())

    def ran(connection, *_):
        if watching.get() and connection.engine is not inspector.sync_engine:
            # A connection already checked out before observation still counts.
            proxy = connection.connection
            pid = proxy.driver_connection.get_server_pid()
            seen.add(pid)
            discarded.discard(pid)
            held.setdefault(proxy.dbapi_connection, (pid, None))

    def invalidated(conn, record, _error):
        # Hard invalidation sends checkin(None, record). Do not release the
        # loan until that event, or infer a return from a missing server PID.
        if conn in held:
            invalidating[record] = conn

    def returned(conn, record):
        loan = held.pop(invalidating.pop(record, conn), None)
        if conn is None and loan is not None:
            discarded.add(loan[0])

    async def capture(phase):
        # Freeze ownership at the boundary. A subsequent check-in, a reused
        # PID, or an idle PostgreSQL sample cannot clear a request loan.
        snapshot = list(held.values())
        all_discarded = bool(seen) and seen <= discarded
        # A provider can recover from an exception raised by the observer.
        # Leave the unfinished phase visible to the final assertion.
        slot = len(samples)
        samples.append((phase, None, [], False))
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
        for pid, poll in snapshot:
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
        samples[slot] = (phase, active, rows, all_discarded)

    event.listen(Engine, "checkout", checkout)
    event.listen(Engine, "before_cursor_execute", ran)
    event.listen(Engine, "invalidate", invalidated)
    event.listen(Engine, "checkin", returned)
    token = watching.set(True)
    try:
        with patch.object(control, "is_stop_requested", observe_stop):
            yield capture
    finally:
        watching.reset(token)
        event.remove(Engine, "checkout", checkout)
        event.remove(Engine, "before_cursor_execute", ran)
        event.remove(Engine, "invalidate", invalidated)
        event.remove(Engine, "checkin", returned)
        await inspector.dispose()
    if expected_phases is not None:
        assert [s[0] for s in samples] == expected_phases, samples
    assert len(samples) >= 2, samples
    for phase, active, rows, all_discarded in samples:
        assert active is not None, phase
        assert rows or all_discarded, phase
        assert set(active) <= {pid for pid, _, _ in rows}, phase
        assert not any(open_tx for pid, _, open_tx in rows if pid in active), samples
        assert not active, samples
