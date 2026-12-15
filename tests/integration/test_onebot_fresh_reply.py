"""Controlled peer exercises production admission/decision/fence. No QQ/provider traffic."""
from __future__ import annotations

import asyncio
import json
from dataclasses import replace

import pytest
import websockets
from sqlalchemy import select

from ling.infra.db import session_scope
from ling.infra.models import IdempotencyKey, OneBotRecoveryInput, utcnow
from ling.kernel import inbound_intake
from ling.kernel.onebot_fresh_reply import FENCE_SCOPE, Receiver, route_key
from ling.kernel.onebot_recovery import _account_digest
from ling.models.router import StreamOutcome
from ling.ports.model import ModelChunk
from tests.integration.conftest import TestEnv
from tests.integration.test_onebot_recovery import GROUP, RECEIVER, _bind, _message, _recall, _send
from tests.integration.test_onebot_reverse_reconnect import _HEADERS, _listener

pytestmark = pytest.mark.w0_web


class ControlledPeer:
    def __init__(self, receiver: Receiver):
        self.receiver = receiver
        self.current = True
        self.calls: list = []
        self.lost = False

    def is_current(self, receiver: Receiver) -> bool:
        return self.current and receiver == self.receiver

    async def accept_once(self, receiver, nonce, text) -> bool:
        assert self.is_current(receiver)
        async with session_scope() as db:
            assert await db.scalar(select(IdempotencyKey.result_ref).where(
                IdempotencyKey.scope == FENCE_SCOPE, IdempotencyKey.key == nonce)) == "reserved"
        self.calls.append((nonce, text))
        if self.lost:
            raise TimeoutError()
        return True


class ControlledRouter:
    def __init__(self):
        self.calls = []
        self.output = '{"text":"在呀，怎么啦？"}'
        self.choice = True
        self.wait = asyncio.Event()
        self.wait.set()

    async def stream(self, config, *, profile, messages, tools, allow_fallback):
        assert tools == () and allow_fallback is False
        self.calls.append((profile, messages))
        await self.wait.wait()
        value = self.output if profile == "dialogue.fast" else json.dumps({"respond": self.choice})
        yield ModelChunk(delta=value, done=True, finish_reason="stop"), StreamOutcome()


def _direct(number, text="在吗", *, mention=RECEIVER):
    return dict(_message(number, text), time=int(utcnow().timestamp()),
                message=[{"type": "at", "data": {"qq": mention}}, {"type": "text", "data": {"text": text}}])


async def _wait(test) -> None:
    async with asyncio.timeout(4):
        while not test():
            await asyncio.sleep(.01)


async def _status(platform_id) -> tuple:
    async with session_scope() as db:
        return (await db.execute(select(OneBotRecoveryInput.status, OneBotRecoveryInput.reason).where(
            OneBotRecoveryInput.platform_id == str(platform_id)))).one_or_none() or (None, None)


async def _reason(mid, code):
    async with asyncio.timeout(4):
        while (await _status(mid))[1] != code:
            await asyncio.sleep(.03)


def _setup(env: TestEnv, monkeypatch, *, peer=True):
    receipt = Receiver(env.settings.actor_id, "default", 1, _account_digest(RECEIVER), str(GROUP))
    sender = ControlledPeer(receipt)
    router = env.app.state.router = ControlledRouter()
    env.app.state.settings = replace(env.app.state.settings, onebot_fresh_mention_route=route_key(receipt))
    if peer:
        # A fixture substitutes the provider capability only on authenticated WS
        # intake. HTTP, projection and production stock NapCat provide no capability.
        original = inbound_intake.process_inbound_payload

        async def inject(*args, **kwargs):
            if kwargs.get("recovery_connection_epoch") is not None and kwargs.get("recovery_transport_verified"):
                kwargs["recovery_peer"] = sender
            return await original(*args, **kwargs)

        monkeypatch.setattr(inbound_intake, "process_inbound_payload", inject)
    return sender, router


async def _ready(env):
    assert await _bind(env, 0) == 1
    second = int(utcnow().timestamp())
    await _wait(lambda: int(utcnow().timestamp()) > second)


async def test_bound_mention_real_ws_and_persisted_once(logged_in: TestEnv, monkeypatch):
    env = logged_in
    peer, router = _setup(env, monkeypatch)
    async with _listener(env, monkeypatch) as (server, uri, _):
        await _ready(env)
        async with websockets.connect(uri, additional_headers=_HEADERS) as ws:
            await ws.send(json.dumps(_direct(303)))
            await _reason(303, "fresh_accepted")
            assert len(peer.calls) == 1 and peer.calls[0][1] == "在呀，怎么啦？"
            assert router.calls[-1][1][-1].content == "在吗"
            await ws.send(json.dumps(_direct(303)))
            assert (await _send(env.client, _direct(303))).json()["duplicate"]
            await _wait(lambda: server.received >= 2)
            from ling.kernel.onebot_recovery import drain
            await drain(env.app)
            assert (await _status(303)) == ("projected", "fresh_accepted")
            assert len(peer.calls) == 1


async def test_unknown_receipt_and_stale_draft_are_not_retried(logged_in: TestEnv, monkeypatch):
    env = logged_in
    peer, router = _setup(env, monkeypatch)
    async with _listener(env, monkeypatch) as (_, uri, _):
        await _ready(env)
        async with websockets.connect(uri, additional_headers=_HEADERS) as ws:
            peer.lost = True
            await ws.send(json.dumps(_direct(304)))
            await _reason(304, "fresh_delivery_unknown")
            await ws.send(json.dumps(_direct(304)))
            router.wait.clear()
            await ws.send(json.dumps(_direct(305)))
            initial = len(router.calls)
            await _wait(lambda: len(router.calls) > initial)
            assert (await _send(env.client, _recall(305))).json()["status"] == "withdrawn"
            router.wait.set()
            await _wait(lambda: not env.app.state.onebot_fresh_work.tasks)
            assert (await _status(305))[1] == "platform_recall"
            assert len(peer.calls) == 1


async def test_unpinned_stock_ws_cannot_call_model_or_send(logged_in: TestEnv, monkeypatch):
    env = logged_in
    peer, router = _setup(env, monkeypatch, peer=False)
    async with _listener(env, monkeypatch) as (server, uri, _):
        await _ready(env)
        async with websockets.connect(uri, additional_headers=_HEADERS) as ws:
            await ws.send(json.dumps(_direct(306)))
            async with asyncio.timeout(3):
                while (await _status(306))[0] != "saved":
                    await asyncio.sleep(.01)
            assert not router.calls and not peer.calls and not env.app.state.onebot_fresh_work.tasks


async def _policy(env, *, debug=False, required=False):
    response = await env.client.put("/v1/settings/draft", json={"dialogue": {
        "direct_inbound_debug": debug, "group_mention_requires_reply": required, "rest_may_skip": False,
    }})
    assert response.is_success
    assert (await env.client.post("/v1/settings/publish", json={"revision": response.json()["revision"]})).is_success


async def test_debug_group_still_chooses_unless_mention_policy_requires_reply(logged_in: TestEnv, monkeypatch):
    env = logged_in
    peer, router = _setup(env, monkeypatch)
    router.choice = False
    async with _listener(env, monkeypatch) as (_, uri, _):
        await _policy(env)
        await _ready(env)
        async with websockets.connect(uri, additional_headers=_HEADERS) as ws:
            await ws.send(json.dumps(_direct(307)))
            await _reason(307, "model_silence")
            assert [name for name, _ in router.calls] == ["dialogue.group"] and not peer.calls
            await _policy(env, debug=True)
            await ws.send(json.dumps(_direct(308)))
            await _reason(308, "model_silence")
            assert [name for name, _ in router.calls] == ["dialogue.group"] * 2 and not peer.calls

            router.choice = True
            await ws.send(json.dumps(_direct(318)))
            await _reason(318, "fresh_accepted")
            assert [name for name, _ in router.calls] == ["dialogue.group"] * 3 + ["dialogue.fast"]
            assert len(peer.calls) == 1

            router.choice = False
            await _policy(env, debug=True, required=True)
            await ws.send(json.dumps(_direct(319)))
            await _reason(319, "fresh_accepted")
            assert [name for name, _ in router.calls] == ["dialogue.group"] * 3 + ["dialogue.fast"] * 2
            assert len(peer.calls) == 2


async def test_recall_during_choice_prevents_second_provider_disclosure(logged_in: TestEnv, monkeypatch):
    env = logged_in
    peer, router = _setup(env, monkeypatch)
    router.wait.clear()
    async with _listener(env, monkeypatch) as (_, uri, _):
        await _policy(env)
        await _ready(env)
        async with websockets.connect(uri, additional_headers=_HEADERS) as ws:
            await ws.send(json.dumps(_direct(309)))
            await _wait(lambda: bool(router.calls))
            assert (await _send(env.client, _recall(309))).json()["status"] == "withdrawn"
            router.wait.set()
            await _wait(lambda: not env.app.state.onebot_fresh_work.tasks)
            assert [name for name, _ in router.calls] == ["dialogue.group"] and not peer.calls


async def test_archived_alias_other_at_missing_time_and_route_off_never_prompt(logged_in: TestEnv, monkeypatch):
    env = logged_in
    peer, router = _setup(env, monkeypatch)
    async with _listener(env, monkeypatch) as (_, uri, _):
        await _ready(env)
        async with websockets.connect(uri, additional_headers=_HEADERS) as ws:
            # HTTP first-seen remains receive-only, including later spelling of same ID.
            assert (await _send(env.client, _direct("000311"))).json()["status"] == "saved"
            for event in (_direct(311), _direct(312, mention="99999"), _direct(313) | {"time": 5},
                          {k: v for k, v in _direct(314).items() if k != "time"}):
                await ws.send(json.dumps(event))
            async with asyncio.timeout(4):
                while (await _status(314))[0] != "saved":
                    await asyncio.sleep(.02)
            env.app.state.settings = replace(env.app.state.settings, onebot_fresh_mention_route="")
            await ws.send(json.dumps(_direct(315)))
            async with asyncio.timeout(4):
                while (await _status(315))[0] != "saved":
                    await asyncio.sleep(.02)
            await _wait(lambda: not env.app.state.onebot_fresh_work.tasks)
            assert not router.calls and not peer.calls


@pytest.mark.parametrize(
    ("kind", "test_app", "finish", "expected_calls"),
    [("anthropic", False, "end_turn", 0), ("fake", False, "stop", 0),
     ("openai_compatible", False, "length", 1), ("openai_compatible", False, None, 1),
     ("chat_responses", False, "tool_calls", 1)],
)
async def test_unsupported_model_or_incomplete_stream_never_becomes_text(kind, test_app, finish, expected_calls):
    from types import SimpleNamespace

    from ling.kernel.onebot_fresh_reply import _TextOnly

    class Router:
        calls = 0

        async def stream(self, *args, **kwargs):
            self.calls += 1
            yield ModelChunk(delta='{"text":"这是残稿"}'), StreamOutcome()
            if finish:
                yield ModelChunk(done=True, finish_reason=finish), StreamOutcome()

    router = Router()
    cfg = SimpleNamespace(test_mode=True, providers={"p": SimpleNamespace(kind=kind)},
                          resolve_profile=lambda _: SimpleNamespace(provider_id="p", usable=True))
    with pytest.raises(ValueError):
        _ = [chunk async for chunk in _TextOnly(router, test_app=test_app).stream(
            cfg, profile="dialogue.fast", messages=[], allow_fallback=False)]
    assert router.calls == expected_calls
