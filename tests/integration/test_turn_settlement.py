"""Attempt settlement at the real Web/transaction boundary."""

from __future__ import annotations

import asyncio
from contextlib import asynccontextmanager

import pytest
from sqlalchemy import select, update

from ling.infra import db
from ling.infra.models import ActorEvent, IdempotencyKey, Message, Turn
from ling.kernel.autonomy import CHOICE_PROMPT
from ling.kernel.turn import ActorSequencer
from ling.ports.model import ModelChunk
from tests.integration.conftest import read_sse
from tests.integration.test_external_plugins_turn import (
    _register,
    endpoint,  # noqa: F401
    plugin_server,  # noqa: F401
    wiring,
)
from tests.integration.test_self_recall import (
    CONTINUE,
    RECALL,
    _web,
    dialogue,  # noqa: F401
)
from tests.regression.chat_fixture import (
    FIRST,
    SECOND,
    ScriptedProvider,
    install_provider,
    new_window,
    publish,
)

pytestmark = pytest.mark.w0_web
TERMINAL = {"turn.completed", "turn.failed", "turn.stopped"}
INPUT = {"client_turn_id": "settle-one", "text": "请说两句。"}


def _fault(monkeypatch, mode):
    """Break only the first final transaction, never the subsequent recovery or retry."""
    original = ActorSequencer.commit_event
    hits = []

    async def inject(self, **kwargs):
        if kwargs["type"] != "turn.completed" or hits or mode == "normal":
            return await original(self, **kwargs)
        if mode == "event":
            hits.append(mode)
            raise RuntimeError("event rejected")
        event = await original(self, **kwargs)
        commit = self._session.commit

        async def commit_once():
            if mode in {"ack", "unknown"}:
                await commit()
            hits.append(mode)
            if mode == "unknown":
                @asynccontextmanager
                async def offline():
                    raise ConnectionError("independent read unavailable")
                    yield

                monkeypatch.setattr(db, "independent_session_scope", offline)
            raise ConnectionError("commit interrupted")

        monkeypatch.setattr(self._session, "commit", commit_once)
        return event

    monkeypatch.setattr(ActorSequencer, "commit_event", inject)
    return hits


async def _facts(turn_id):
    async with db.independent_session_scope() as check:
        turn = await check.get(Turn, turn_id)
        messages = (await check.scalars(select(Message).where(Message.turn_id == turn_id))).all()
        events = (await check.scalars(select(ActorEvent).where(ActorEvent.causation_id == turn_id))).all()
        user, = [m for m in messages if m.role == "user"]
        return turn, user, [m for m in messages if m.role == "actor"], events


async def _dialogue(env, gate=None):
    await publish(env, {"dialogue": {"private_may_stay_silent": False}})
    window = await new_window(env)

    generations = []

    async def stream(request):
        # Private response selection precedes the streamed reply. Only gate and count reply attempts.
        if any(m.role == "system" and CHOICE_PROMPT.strip() in m.content for m in request.messages):
            yield ModelChunk(delta='{"respond":true}')
            yield ModelChunk(done=True, finish_reason="stop")
            return
        generations.append(request)
        yield ModelChunk(delta=FIRST)
        if gate:
            await gate()
        yield ModelChunk(delta=SECOND)
        yield ModelChunk(done=True, finish_reason="stop")

    provider = ScriptedProvider(stream)
    install_provider(env, provider)
    return f"/v1/sessions/{window}/turns", generations


@pytest.mark.parametrize("mode", ["normal", "event", "commit", "ack"])
async def test_one_terminal_after_commit_or_independent_recovery(logged_in, monkeypatch, mode):
    path, generations = await _dialogue(logged_in)
    hits = _fault(monkeypatch, mode)
    client = logged_in.client
    wire = await read_sse(await client.post(path, json=INPUT))
    assert hits == ([] if mode == "normal" else [mode])
    tid = wire[0][1]["turn_id"]
    assert "".join(d["text"] for name, d in wire if name == "delta") == FIRST + SECOND
    saved = mode in {"normal", "ack"}
    expected = "completed" if saved else "failed"
    turn, user, replies, events = await _facts(tid)
    assert (turn.state, turn.attempt) == (expected, 1)
    assert [name for name, _ in wire if name in TERMINAL] == ["turn." + expected]
    assert wire[-1][1]["state"] == expected
    assert len(replies) == len(events) == int(saved)
    if saved:
        assert wire[-1][1]["message"]["message_id"] == replies[0].id
        assert replies[0].text == FIRST + SECOND and events[0].type == "turn.completed"
    else:
        assert user.handled_as == "failed"
        assert wire[-1][1]["error"]["retriable"] and not wire[-1][1].get("message")
    replay = await read_sse(await client.post(path, json=INPUT))
    assert replay[-1][0] == wire[-1][0] and len(generations) == 1
    resume = await read_sse(await client.get(f"/v1/turns/{tid}/resume?attempt=1"))
    assert resume[-1][0] == "turn.finished" and resume[-1][1]["state"] == expected
    retry = await client.post(f"/v1/turns/{tid}/retry")
    if saved:
        assert retry.status_code == 409 and len(generations) == 1
        late = await client.post(f"/v1/turns/{tid}/stop?attempt=1")
        assert late.status_code == 200 and late.json()["state"] == "completed"
        assert late.json()["was_running"] is False
        after, _, messages, facts = await _facts(tid)
        assert (after.state, messages[0].id, facts[0].id) == ("completed", replies[0].id, events[0].id)
        return
    assert retry.status_code == 200
    retry_events = await read_sse(retry)
    assert retry_events[0][1]["attempt"] == 2 and retry_events[-1][0] == "turn.completed"
    assert len(generations) == 2
    turn, original, replies, events = await _facts(tid)
    assert (turn.attempt, turn.state, original.id) == (2, "completed", user.id)
    assert [r.attempt for r in replies] == [2]
    assert [e.payload["attempt"] for e in events] == [2]


async def test_lost_ack_and_unavailable_lookup_never_announces_failure(logged_in, monkeypatch):
    path, generations = await _dialogue(logged_in)
    with monkeypatch.context() as patch:
        hits = _fault(patch, "unknown")
        wire = await read_sse(await logged_in.client.post(path, json=INPUT))
    assert hits == ["unknown"]
    assert not any(name in TERMINAL for name, _ in wire)
    assert wire[-1][0] == "turn.checking" and wire[-1][1]["retriable"] is False
    tid = wire[0][1]["turn_id"]
    turn, _, replies, events = await _facts(tid)
    assert turn.state == "completed" and len(replies) == len(events) == 1
    replay = await read_sse(await logged_in.client.post(path, json=INPUT))
    assert replay[-1][1]["message"]["message_id"] == replies[0].id
    assert (await logged_in.client.post(f"/v1/turns/{tid}/retry")).status_code == 409
    assert len(generations) == 1


async def test_late_completion_stop_and_resume_are_scoped_to_attempt(logged_in):
    held, release = asyncio.Event(), asyncio.Event()

    async def gate():
        held.set()
        await release.wait()

    path, generations = await _dialogue(logged_in, gate)
    client = logged_in.client
    first = asyncio.create_task(client.post(path, json=INPUT))
    try:
        await asyncio.wait_for(held.wait(), 10)
        duplicate = await read_sse(await client.post(path, json=INPUT))
        tid = duplicate[0][1]["turn_id"]
        async with db.session_scope() as session:
            await session.execute(update(Turn).where(Turn.id == tid).values(attempt=2, state="streaming"))
        late = await client.post(f"/v1/turns/{tid}/stop?attempt=1")
        resume = await client.get(f"/v1/turns/{tid}/resume?attempt=1")
    finally:
        release.set()
        wire = await read_sse(await first)
    assert len(generations) == 1
    assert not any(name in TERMINAL for name, _ in duplicate)
    assert late.status_code == resume.status_code == 409
    assert [name for name, _ in wire if name in TERMINAL] == ["turn.stopped"]
    assert wire[-1][1]["attempt"] == 1 and not wire[-1][1].get("message")
    turn, _, replies, events = await _facts(tid)
    assert (turn.state, turn.attempt, replies, events) == ("streaming", 2, [], [])


@pytest.mark.parametrize("mode", ["commit", "ack", "command_unconfirmed"])
async def test_retry_does_not_repeat_external_command(
    logged_in, monkeypatch, endpoint, plugin_server, mode,  # noqa: F811
):
    await wiring._bind_model(logged_in, enabled=True)
    await _register(logged_in)
    if mode == "command_unconfirmed":
        from ling.capabilities.external_plugins_service import ExternalPluginService

        invoke = ExternalPluginService.invoke
        hits = []

        async def lose_response(self, **kwargs):
            response = await invoke(self, **kwargs)
            if not hits:
                hits.append(mode)
                raise TimeoutError("command response lost")
            return response

        monkeypatch.setattr(ExternalPluginService, "invoke", lose_response)
    else:
        hits = _fault(monkeypatch, mode)
    window = await new_window(logged_in)
    path = f"/v1/sessions/{window}/turns"
    client = logged_in.client
    data = dict(INPUT, text="/plugincmd example.notes lookup 茶")
    wire = await read_sse(await client.post(path, json=data))
    assert hits == [mode]
    tid = wire[0][1]["turn_id"]
    assert len(plugin_server.calls) == 1 and plugin_server.calls[0]["method"] == "commands.call"
    replay = await read_sse(await client.post(path, json=data))
    assert replay[-1][0] == wire[-1][0]
    retry = await client.post(f"/v1/turns/{tid}/retry")
    if mode == "ack":
        assert wire[-1][0] == "turn.completed" and retry.status_code == 409
        assert "插件返回的真实结果" in replay[-1][1]["message"]["text"]
    else:
        assert wire[-1][0] == "turn.failed" and retry.status_code == 409
        assert wire[-1][1]["error"]["retriable"] is False
        assert replay[-1][1]["error"]["retriable"] is False
    assert len(plugin_server.calls) == 1
    async with db.independent_session_scope() as check:
        claim = await check.get(IdempotencyKey, plugin_server.calls[0]["request_id"])
        assert claim.key == tid
        assert claim.result_ref == (None if mode == "command_unconfirmed" else "responded")
    independent = await client.post(path, json=dict(data, client_turn_id="another-command"))
    assert (await read_sse(independent))[-1][0] == "turn.completed"
    assert len(plugin_server.calls) == 2
    assert plugin_server.calls[0]["request_id"] != plugin_server.calls[1]["request_id"]


@pytest.mark.parametrize("boundary", ["find_turn", "bump_attempt"])
async def test_concurrent_requests_claim_only_one_generation(logged_in, monkeypatch, boundary):
    from ling.domains.conversation.service import ConversationService

    path, generations = await _dialogue(logged_in)
    client = logged_in.client
    if boundary == "bump_attempt":
        hits = _fault(monkeypatch, "event")
        first = await read_sse(await client.post(path, json=INPUT))
        assert hits == ["event"] and first[-1][0] == "turn.failed"
        path = f"/v1/turns/{first[0][1]['turn_id']}/retry?attempt=1"

    barrier = asyncio.Barrier(2)
    advance = getattr(ConversationService, boundary)

    async def race(self, *args, **kwargs):
        if boundary == "find_turn":
            existing = await advance(self, *args, **kwargs)
            if existing is None:
                await asyncio.wait_for(barrier.wait(), 5)
            return existing
        await asyncio.wait_for(barrier.wait(), 5)
        return await advance(self, *args, **kwargs)

    monkeypatch.setattr(ConversationService, boundary, race)
    results = await asyncio.gather(client.post(path, json=INPUT), client.post(path, json=INPUT))
    retry = boundary == "bump_attempt"
    assert sorted(r.status_code for r in results) == ([200, 409] if retry else [200, 200])
    streams = [await read_sse(r) for r in results if r.status_code == 200]
    (tid,) = {frames[0][1]["turn_id"] for frames in streams}
    assert sum(not frames[0][1].get("replayed", False) for frames in streams) == 1
    assert all(frames[-1][0] in {"turn.completed", "turn.resumed"} for frames in streams)
    turn, _, replies, events = await _facts(tid)
    assert len(generations) == turn.attempt == (2 if retry else 1)
    assert len(replies) == len(events) == 1 and replies[0].attempt == turn.attempt


async def test_confirm_before_announcement_and_keep_live_deltas(logged_in, monkeypatch):
    """The terminal frame must wait even when there is no injected exception."""
    path, _ = await _dialogue(logged_in)
    original = ActorSequencer.commit_event
    sequence = []
    transport = logged_in.client._transport
    app = transport.app

    async def observe(scope, receive, send):
        async def capture(message):
            if message["type"] == "http.response.body":
                for line in message.get("body", b"").splitlines():
                    if line.startswith(b"event: "):
                        sequence.append(line[7:].decode())
            await send(message)

        await app(scope, receive, capture)

    async def track(self, **kwargs):
        event = await original(self, **kwargs)
        if kwargs["type"] == "turn.completed":
            commit = self._session.commit

            async def commit_once():
                await commit()
                sequence.append("committed")

            monkeypatch.setattr(self._session, "commit", commit_once)
        return event

    monkeypatch.setattr(transport, "app", observe)
    monkeypatch.setattr(ActorSequencer, "commit_event", track)
    response = await logged_in.client.post(path, json=INPUT)
    assert response.status_code == 200
    assert sequence.index("delta") < sequence.index("committed") < sequence.index("turn.completed")


@pytest.mark.parametrize("mode", ["commit", "ack", "stop"])
async def test_recall_survives_turn_commit_interruption(
    logged_in, monkeypatch, dialogue, mode,  # noqa: F811
):
    dialogue.replies.extend(["第一条", "第二条"])
    dialogue.decisions.extend([(CONTINUE, "stop"), (RECALL, "stop")])
    wid = await new_window(logged_in)
    first = (await _web(logged_in, wid, "first"))[-1][1]["message"]["message_id"]
    second = (await _web(logged_in, wid, "second"))[-1][1]["message"]["message_id"]
    if mode == "stop":
        from ling.kernel import turn

        withdraw = turn.execute_recall
        hits = []

        async def stop_after_receipt(*args, **kwargs):
            result = await withdraw(*args, **kwargs)
            async with db.independent_session_scope() as reader:
                tid = await reader.scalar(select(Turn.id).where(
                    Turn.window_id == wid, Turn.client_turn_id == "withdraw",
                ))
            stop = await logged_in.client.post(f"/v1/turns/{tid}/stop?attempt=1")
            if stop.json()["state"] == "stopping":
                hits.append(mode)
            return result

        monkeypatch.setattr(turn, "execute_recall", stop_after_receipt)
    else:
        hits = _fault(monkeypatch, mode)
    expected = "turn.failed" if mode == "commit" else "turn.completed"
    events = await _web(logged_in, wid, "withdraw", expected=expected)
    assert hits == [mode]
    assert [name for name, _ in events if name in TERMINAL] == [expected]
    done = events[-1][1]
    tid = done["turn_id"]
    replay = (await _web(logged_in, wid, "withdraw", expected=expected))[-1][1]
    resume = await read_sse(await logged_in.client.get(f"/v1/turns/{tid}/resume?attempt=1"))
    if mode != "commit":
        result = done["recall_result"]
        assert result["state"] == "recalled" and result["message_id"] == second
        assert result == replay["recall_result"] == resume[-1][1]["recall_result"]
    else:
        assert done["error"]["retriable"] is replay["error"]["retriable"] is False
        assert resume[-1][1]["retriable"] is False
    assert (await logged_in.client.post(f"/v1/turns/{tid}/retry?attempt=1")).status_code == 409
    assert dialogue.calls == ["language", "behavior", "language", "behavior"]
    async with db.independent_session_scope() as reader:
        assert (await reader.get(Message, second)).recall_state == "recalled"
        assert (await reader.get(Message, first)).recall_state is None


@pytest.mark.parametrize("revoked", [False, True])
async def test_explicit_command_not_dispatched_can_retry_with_current_permission(
    logged_in, monkeypatch, endpoint, plugin_server, revoked,  # noqa: F811
):
    from ling.kernel import turn

    await wiring._bind_model(logged_in, enabled=True)
    await _register(logged_in)
    window = await new_window(logged_in)
    path = f"/v1/sessions/{window}/turns"
    client = logged_in.client
    hits = []

    async def before_dispatch(*args, **kwargs):
        hits.append("before")
        raise ConnectionError("preflight unavailable")

    with monkeypatch.context() as patch:
        patch.setattr(turn, "external_allowed", before_dispatch)
        wire = await read_sse(await client.post(path, json=dict(INPUT, text="/plugincmd example.notes lookup 茶")))
    tid = wire[0][1]["turn_id"]
    assert hits == ["before"] and not plugin_server.calls
    assert wire[-1][0] == "turn.failed" and wire[-1][1]["error"]["retriable"] is True
    if revoked:
        revoked_response = await client.post("/v1/plugins/example.notes/disable")
        assert revoked_response.status_code == 200
    retry = await client.post(f"/v1/turns/{tid}/retry?attempt=1")
    assert retry.status_code == 200
    result = (await read_sse(retry))[-1]
    assert result[0] == "turn.completed" and result[1]["attempt"] == 2
    if revoked:
        assert not plugin_server.calls
    else:
        assert [call["method"] for call in plugin_server.calls] == ["commands.call"]
        assert "插件返回的真实结果" in result[1]["message"]["text"]


@pytest.mark.parametrize("mode", ["normal", "commit", "ack"])
async def test_screen_mirror_uses_only_the_committed_reply(logged_in, monkeypatch, mode):
    from connectors.sdk.universal import Client

    from tests.integration.test_universal_dispatch import take
    from tests.integration.test_universal_links import grant, register

    path, generations = await _dialogue(logged_in)
    window = path.split("/")[-2]
    peer = Client("desk", "display", "example")
    peer.register({"id": "screen", "kind": "display"})
    key = await register(logged_in, peer, "poll")
    url = f"/v1/universal/{key}/frames"
    client = logged_in.client
    welcome = await client.post(url, json=peer.hello(), headers=peer.headers())
    headers = {**peer.headers(), "x-ling-link": welcome.json()["lease"]}
    catalog = await client.post(url, json=peer.catalog({"request_id": "1"}), headers=headers)
    assert catalog.json()["type"] == "catalog.accepted"
    await grant(logged_in, key, window, "screen", mode="mirror")
    hits = _fault(monkeypatch, mode)
    wire = await read_sse(await client.post(path, json=INPUT))
    assert hits == ([] if mode == "normal" else [mode])
    assert wire[-1][0] == ("turn.failed" if mode == "commit" else "turn.completed")
    await read_sse(await client.post(path, json=INPUT))
    assert len(generations) == 1
    frame = await take(logged_in, key)
    if mode == "commit":
        assert frame is None
    else:
        assert frame["capability"] == "screen" and frame["args"] == {"text": FIRST + SECOND}
        assert await take(logged_in, key) is None
