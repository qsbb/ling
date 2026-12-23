"""A retry must not erase an outcome decided without an actor event."""

import asyncio
from datetime import timedelta

import pytest
from sqlalchemy import select

from ling import worker
from ling.contracts.v1 import TurnState
from ling.domains.conversation.service import ConversationService, ReplyReceiptTarget
from ling.infra import db
from ling.infra.models import IdempotencyKey
from ling.kernel.turn_settlement import TurnSettlement
from ling.ports.model import ModelChunk
from tests.integration.conftest import read_sse
from tests.integration.test_turn_settlement import INPUT, TERMINAL, _facts
from tests.integration.turn_commit_fault import interrupt_completion
from tests.regression.chat_fixture import ReplyProvider, install_provider, new_window, publish

pytestmark = pytest.mark.w0_web
FIRST = "这一次说月光。"
SECOND = "接下来说晚风。"


async def _resume(client, tid, attempt, state, *, retriable=False, since=0):
    response = await client.get(f"/v1/turns/{tid}/resume?attempt={attempt}&since={since}")
    assert response.status_code == 200, response.text
    frames = await read_sse(response)
    assert [name for name, _ in frames if name != "delta"] == ["turn.resumed", "turn.finished"]
    for name, data in frames:
        assert (data["turn_id"], data["attempt"]) == (tid, attempt)
        if name != "delta":
            assert data["state"] == state and data["retriable"] is retriable
    return "".join(data["text"] for name, data in frames if name == "delta")


@pytest.mark.parametrize("mode", ["event", "rollback"])
@pytest.mark.parametrize("offline", [False, True])
async def test_failed_attempt_survives_retry_and_stream_eviction(logged_in, monkeypatch, mode, offline):
    env = logged_in
    await publish(env, {"dialogue": {"private_may_stay_silent": False}})
    window = await new_window(env)
    reads = []

    async def answer(request):
        yield ModelChunk(delta=FIRST if len(provider.generations) == 1 else SECOND)
        yield ModelChunk(done=True, finish_reason="stop")

    async def unavailable(self, *args, **kwargs):
        reads.append(self.target.turn_id)
        raise ConnectionError("initial read unavailable")

    provider = ReplyProvider(answer)
    install_provider(env, provider)
    client = env.client
    with interrupt_completion(env, monkeypatch, mode) as hits, monkeypatch.context() as patch:
        if offline:
            patch.setattr(TurnSettlement, "_resolve", unavailable)
        frames = await read_sse(await client.post(f"/v1/sessions/{window}/turns", json=INPUT))
    tid = frames[0][1]["turn_id"]
    assert hits == [mode] and reads == ([tid] if offline else [])
    assert "".join(data["text"] for name, data in frames if name == "delta") == FIRST
    assert [n for n, _ in frames if n in TERMINAL] == ([] if offline else ["turn.failed"])
    turn, source, replies, events = await _facts(tid)
    assert not replies and not events and turn.state == ("streaming" if offline else "failed")
    retry_url = f"/v1/turns/{tid}/retry?attempt=1"
    if offline:
        assert frames[-1][0] == "turn.checking" and frames[-1][1]["retriable"] is False
        assert (await client.post(retry_url)).status_code == 409
        future = worker.utcnow() + timedelta(minutes=worker.DANGLING_TURN_MINUTES, seconds=1)
        with monkeypatch.context() as patch:
            patch.setattr(worker, "utcnow", lambda: future)
            counts = await asyncio.gather(worker.recover_dangling_turns(), worker.recover_dangling_turns())
        assert sorted(counts) == [0, 1]

    assert await _resume(client, tid, 1, "failed", retriable=True) == FIRST
    retry = await read_sse(await client.post(retry_url))
    assert retry[-1][0] == "turn.completed" and retry[-1][1]["message"]["text"] == SECOND
    assert await _resume(client, tid, 2, "completed") == SECOND
    assert await _resume(client, tid, 1, "failed") == FIRST
    assert await _resume(client, tid, 1, "failed", since=1) == ""
    env.app.state.stream_log.clear(turn_id=tid, attempt=1)
    assert await _resume(client, tid, 1, "failed") == ""
    assert (await client.post(retry_url)).status_code == 409

    # Even a delayed cancellation from the first process must report the known failure.
    old = TurnSettlement(ReplyReceiptTarget(window, tid, 1, None), asyncio.Queue())
    await old.recover(stopped=True, changed=True)
    late = old.queue.get_nowait()
    assert late.event == "turn.failed" and late.data["superseded"] and late.data["attempt"] == 1
    assert late.data["retriable"] is False and "message" not in late.data
    head, original, replies, events = await _facts(tid)
    assert len(provider.choices) == 1
    assert (head.attempt, head.state, original.id, len(provider.generations)) == (2, "completed", source.id, 2)
    assert [(m.attempt, m.text) for m in replies] == [(2, SECOND)]
    assert [(e.payload["attempt"], e.type) for e in events] == [(2, "turn.completed")]


async def test_retry_while_stopping_seals_only_the_attempt_it_replaces(logged_in):
    client = logged_in.client
    window = await new_window(logged_in)
    async with db.session_scope() as session:
        service = ConversationService(session)
        turn = await service.create_turn(window, client_turn_id="unfinished", config_revision=0)
        tid = turn.id
        await service.add_message(window, role="user", text="再讲一遍", turn_id=tid)
        await service.set_turn_state(tid, TurnState.streaming)
    stopped = await client.post(f"/v1/turns/{tid}/stop?attempt=1")
    assert stopped.json()["state"] == "stopping"
    async with db.session_scope() as session:
        advanced = await ConversationService(session).bump_attempt(tid, expected_attempt=1)
        assert advanced.attempt == 2
        await session.rollback()
    async with db.independent_session_scope() as check:
        row = await ConversationService(check).get_turn(tid)
        assert (row.attempt, row.state) == (1, "stopping")
        assert not await check.scalar(select(IdempotencyKey.id).filter_by(scope="turn.retry_source"))

    responses = await asyncio.gather(*(client.post(f"/v1/turns/{tid}/retry?attempt=1") for _ in range(2)))
    assert sorted(r.status_code for r in responses) == [200, 409]
    assert await _resume(client, tid, 1, "stopped") == ""
    assert (await client.post(f"/v1/turns/{tid}/stop?attempt=1")).status_code == 409
    head, _, _, events = await _facts(tid)
    assert (head.attempt, head.state) == (2, "completed")
    assert [(e.payload["attempt"], e.type) for e in events] == [(2, "turn.completed")]


@pytest.mark.parametrize("phase", ["before_start", "during_stream", "model_failure"])
async def test_existing_terminal_events_survive_and_missing_stop_is_saved(logged_in, monkeypatch, phase):
    from ling.kernel.turn import TurnCoordinator
    from ling.ports.model import ModelError, ModelErrorKind

    await publish(logged_in, {"dialogue": {"private_may_stay_silent": False}})
    window = await new_window(logged_in)
    client = logged_in.client
    ready, release = asyncio.Event(), asyncio.Event()
    original = TurnCoordinator.run_turn
    tids = []

    async def gate(self, **kwargs):
        tids.append(kwargs["turn_id"])
        if phase == "before_start":
            ready.set()
            await release.wait()
        return await original(self, **kwargs)

    async def stream(request):
        if phase == "model_failure" and not release.is_set():
            raise ModelError(ModelErrorKind.timeout, "上游中断")
        if phase == "during_stream" and not release.is_set():
            yield ModelChunk(delta=FIRST)
            ready.set()
            await release.wait()
        else:
            yield ModelChunk(delta=SECOND)
        yield ModelChunk(done=True, finish_reason="stop")

    provider = ReplyProvider(stream)
    install_provider(logged_in, provider)
    monkeypatch.setattr(TurnCoordinator, "run_turn", gate)
    state = "failed" if phase == "model_failure" else "stopped"
    async with asyncio.timeout(15):
        task = asyncio.create_task(client.post(f"/v1/sessions/{window}/turns", json=INPUT))
        try:
            if phase != "model_failure":
                await ready.wait()
                stop = await client.post(f"/v1/turns/{tids[0]}/stop?attempt=1")
                assert stop.json()["state"] in {"stopping", "stopped"}
                release.set()
            wire = await read_sse(await task)
        finally:
            release.set()
            await task
    tid, = tids
    assert [name for name, _ in wire if name in TERMINAL] == ["turn." + state]
    first, _, messages, before = await _facts(tid)
    assert (first.attempt, first.state) == (1, state)
    assert len(provider.choices) == 1
    if phase == "before_start":
        assert not provider.generations and not messages
    assert [e.type for e in before] == ([] if phase == "before_start" else ["turn." + state])
    retry = await read_sse(await client.post(f"/v1/turns/{tid}/retry?attempt=1"))
    assert retry[-1][0] == "turn.completed" and retry[-1][1]["attempt"] == 2
    assert await _resume(client, tid, 1, state) == (FIRST if phase == "during_stream" else "")
    _, _, _, after = await _facts(tid)
    assert [(e.id, e.revision) for e in after if e.payload["attempt"] == 1] == [
        (e.id, e.revision) for e in before
    ]
    async with db.independent_session_scope() as check:
        records = await check.scalars(select(IdempotencyKey.result_ref).filter_by(scope="turn.retry_source"))
        assert records.all() == (["stopped"] if phase == "before_start" else [])
