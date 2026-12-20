"""PostgreSQL is the arbiter for each actor's event timeline."""

from __future__ import annotations

import asyncio

import pytest
from sqlalchemy import text
from sqlalchemy.exc import IntegrityError

from ling.contracts.v1 import Origin
from ling.infra import db
from ling.infra.models import ActorEvent, ActorState
from ling.kernel.turn import ActorSequencer, StaleRevisionError

ACTOR = "shared-actor"


def _writer(session, actor=ACTOR):
    return ActorSequencer(session, actor_id=actor, persona_id="persona-a")


async def _write(session, name, *, expected=None, actor=ACTOR):
    event = await _writer(session, actor).commit_event(
        type=name, payload={"name": name}, expected_revision=expected, origin=Origin.user_statement,
    )
    return event.revision


async def _read(actor=ACTOR):
    async with db.independent_session_scope() as reader:
        state = await reader.get(ActorState, actor)
        events = await _writer(reader, actor).timeline()
        return state.revision if state else None, [(event.payload["name"], event.revision) for event in events]


@pytest.mark.parametrize("conditional", [False, True])
@pytest.mark.parametrize("initial", [0, 1])
@pytest.mark.parametrize("rollback", [False, True])
async def test_concurrent_commits_wait_for_the_real_counter(web_env, initial, rollback, conditional):
    if initial:
        async with db.session_scope() as seed:
            assert await _write(seed, "seed") == 1

    other_pid = asyncio.Future()

    async def second():
        async with db.session_scope() as other:
            other_pid.set_result(await other.scalar(text("select pg_backend_pid()")))
            return await _write(other, "persona.updated", expected=initial if conditional else None)

    async with db.session_scope() as first:
        first_pid = await first.scalar(text("select pg_backend_pid()"))
        assert await _write(first, "turn.completed") == initial + 1
        waiting = asyncio.create_task(second())
        pid = await other_pid
        assert pid != first_pid
        blocked = False
        async with asyncio.timeout(5):
            while not waiting.done() and not blocked:
                blocked = first_pid in await first.scalar(
                    text("select pg_blocking_pids(:pid)"), {"pid": pid},
                )
                await asyncio.sleep(0.01)
        if rollback:
            await first.rollback()
    if conditional and not rollback:
        with pytest.raises(StaleRevisionError):
            await asyncio.wait_for(waiting, 5)
        assert blocked
        winners = [("turn.completed", initial + 1)]
        if initial:
            winners.append(("seed", 1))
        assert await _read() == (initial + 1, winners)
        return
    actual = await asyncio.wait_for(waiting, 5)
    assert blocked, "The two transactions must overlap inside PostgreSQL"
    end = initial + (1 if rollback else 2)
    assert actual == end
    expected = [("persona.updated", end)]
    if not rollback:
        expected.append(("turn.completed", initial + 1))
    if initial:
        expected.append(("seed", 1))
    assert await _read() == (end, expected)
    async with db.session_scope() as later:
        assert await _write(later, "persona.activated", expected=end) == end + 1


async def test_expected_revision_checks_the_database_not_a_cached_instance(web_env):
    async with db.session_scope() as seed:
        assert await _write(seed, "seed", expected=0) == 1
    async with db.session_scope() as stale:
        cached = await stale.get(ActorState, ACTOR)
        async with db.session_scope() as other:
            assert await _write(other, "concurrent", expected=1) == 2
        assert cached.revision == 1
        with pytest.raises(StaleRevisionError):
            await _write(stale, "rejected", expected=1)
        assert await _writer(stale).next_revision() == 3
        assert await _write(stale, "fresh", expected=2) == 3
        assert cached.revision == 3
    assert await _read() == (3, [("fresh", 3), ("concurrent", 2), ("seed", 1)])


async def test_bad_initial_expectation_leaves_no_row_and_actors_are_independent(web_env):
    async with db.session_scope() as first:
        with pytest.raises(StaleRevisionError):
            await _write(first, "stale", expected=5)
    assert await _read() == (None, [])
    async with db.session_scope() as first:
        assert await _write(first, "one", expected=0) == 1
        async with db.session_scope() as other:
            assert await asyncio.wait_for(_write(other, "one", actor="other", expected=0), 5) == 1
    assert await _read() == await _read("other") == (1, [("one", 1)])


async def test_persona_and_chat_publish_both_events_when_their_commits_overlap(logged_in, monkeypatch):
    from tests.integration.conftest import read_sse
    from tests.regression.chat_fixture import new_window

    client = logged_in.client
    window_id = await new_window(logged_in)
    original = ActorSequencer.commit_event
    hold = asyncio.Event()
    turn_pid, persona_pid = asyncio.Future(), asyncio.Future()

    async def observe(self, **kwargs):
        if kwargs["type"] == "persona.updated":
            persona_pid.set_result(await self._session.scalar(text("select pg_backend_pid()")))
        event = await original(self, **kwargs)
        if kwargs["type"] == "turn.completed":
            turn_pid.set_result(await self._session.scalar(text("select pg_backend_pid()")))
            await hold.wait()
        return event

    monkeypatch.setattr(ActorSequencer, "commit_event", observe)
    chat = asyncio.create_task(client.post(
        f"/v1/sessions/{window_id}/turns", json={"client_turn_id": "chat", "text": "你好"},
    ))
    try:
        first = await asyncio.wait_for(turn_pid, 10)
        edit = asyncio.create_task(client.put("/v1/persona", json={"display_name": "知秋"}))
        second = await asyncio.wait_for(persona_pid, 10)
        assert first != second
        async with db.independent_session_scope() as reader, asyncio.timeout(5):
            while first not in await reader.scalar(text("select pg_blocking_pids(:pid)"), {"pid": second}):
                assert not edit.done()
                await asyncio.sleep(0.01)
    finally:
        hold.set()
    response, changed = await asyncio.wait_for(asyncio.gather(chat, edit), 10)
    assert (await read_sse(response))[-1][0] == "turn.completed"
    assert changed.status_code == 200
    events = (await client.get("/v1/actor/timeline")).json()["events"]
    assert [(e["type"], e["revision"]) for e in events] == [
        ("persona.updated", 2), ("turn.completed", 1),
    ]
    assert events[0]["id"] != events[1]["id"]
    assert events[1]["window_id"] == window_id


async def test_direct_duplicate_revision_is_rejected_by_the_database(web_env):
    async with db.session_scope() as seed:
        assert await _write(seed, "first") == 1
    with pytest.raises(IntegrityError) as exc:
        async with db.session_scope() as session:
            session.add(ActorEvent(
                id="different-event", actor_id=ACTOR, persona_id="other-persona",
                type="second", origin=Origin.user_statement.value, visibility="subject_private",
                revision=1, payload={"name": "second"},
            ))
    assert "uq_actor_event_revision" in str(exc.value)
    assert await _read() == (1, [("first", 1)])



async def test_timeline_exposes_the_old_revision_only_for_mapped_events(logged_in):
    async with db.session_scope() as session:
        session.add_all([
            ActorEvent(
                id="mapped", actor_id=logged_in.settings.actor_id, persona_id="p", type="turn.completed",
                origin=Origin.model_inference.value, visibility="subject_private", revision=3, original_revision=2,
            ),
            ActorEvent(
                id="normal", actor_id=logged_in.settings.actor_id, persona_id="p", type="turn.completed",
                origin=Origin.model_inference.value, visibility="subject_private", revision=4,
            ),
        ])
    timeline = (await logged_in.client.get("/v1/actor/timeline")).json()["events"]
    assert [(e["id"], e["revision"]) for e in timeline] == [("normal", 4), ("mapped", 3)]
    assert "original_revision" not in timeline[0]
    assert timeline[1]["original_revision"] == 2
