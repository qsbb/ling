"""Fresh route proof: real reverse WS/HTTP and PostgreSQL, all providers in-process fixtures."""
from __future__ import annotations

import asyncio
import json
from dataclasses import replace
from datetime import UTC, datetime, timedelta

import pytest
import websockets
from sqlalchemy import func, select

from ling.infra.db import session_scope
from ling.infra.models import IdempotencyKey, Message, Turn, Window, utcnow
from ling.kernel import onebot_recovery
from ling.kernel.onebot_fresh_fixture import FENCE_SCOPE, FreshGroupFixture, Receiver
from tests.integration.conftest import TestEnv
from tests.integration.test_onebot_recovery import (
    GROUP,
    RECEIVER,
    SENDER,
    _message,
    _real_http,
    _recall,
    _send,
    _state,
)
from tests.integration.test_onebot_recovery import (
    _bind as _commit_bind,
)
from tests.integration.test_onebot_reverse_reconnect import _HEADERS, _HEARTBEAT, _listener, _seen

pytestmark = pytest.mark.w0_web


class FixtureModel:
    def __init__(self, text: str | None = "在呢，怎么啦？") -> None:
        self.input: list[str] = []
        self.text = text
        self.release = asyncio.Event()
        self.release.set()

    async def __call__(self, body: str) -> str | None:
        self.input.append(body)
        await self.release.wait()
        return self.text


class LocalReceiptProvider:
    """A separately pinned recipient; no NapCat, no DNS, no transport credentials."""

    def __init__(self, route: Receiver, *, lost_receipt: bool = False) -> None:
        self.route = route
        self.calls: list[tuple[Receiver, str, str]] = []
        self.accepted: dict[str, str] = {}
        self.lost_receipt = lost_receipt

    async def accept_once(self, route: Receiver, nonce: str, text: str) -> bool:
        self.calls.append((route, nonce, text))
        # Proves the reservation is visible through a separate DB connection
        # before an external effect could be accepted.
        assert dict(await _fences()).get(nonce) == "reserved"
        if route != self.route or nonce in self.accepted:
            return False
        # No await between the independently pinned account check and acceptance.
        self.accepted[nonce] = text
        if self.lost_receipt:
            raise BrokenPipeError("fixture lost receipt")
        return True


async def _fences() -> list[tuple[str, str]]:
    async with session_scope() as db:
        rows = await db.execute(
            select(IdempotencyKey.key, IdempotencyKey.result_ref).where(IdempotencyKey.scope == FENCE_SCOPE)
        )
        return [(key, state) for key, state in rows]


def _enable(env: TestEnv, model: FixtureModel, *, lost_receipt: bool = False, epoch: int = 1,
            pinned_account: str = RECEIVER) -> LocalReceiptProvider:
    receipt = Receiver(env.settings.actor_id, "default", epoch, onebot_recovery._account_digest(RECEIVER), str(GROUP))
    provider = LocalReceiptProvider(
        replace(receipt, account_digest=onebot_recovery._account_digest(pinned_account)),
        lost_receipt=lost_receipt,
    )
    elapsed = datetime.fromtimestamp(int(utcnow().timestamp()), tz=UTC) - timedelta(seconds=2)
    env.app.state._onebot_fresh_group_fixture = FreshGroupFixture(receipt, elapsed, model, provider)
    return provider


async def _past_second(cutoff: int) -> None:
    # A delayed event loop can resume after both the clock boundary and a timer.
    # Check the timestamp used by the event, even when the wakeup was late.
    remaining = cutoff + 1 - utcnow().timestamp()
    if remaining > 0:
        await asyncio.sleep(min(remaining, 1.0) + 0.01)
    assert int(utcnow().timestamp()) > cutoff


async def _bind(env: TestEnv, epoch: int) -> int:
    # NapCat only asserts whole-second time; wait until a conservative first
    # timestamp can unambiguously be newer than the persisted binding.
    result = await _commit_bind(env, epoch)
    await _past_second(int(utcnow().timestamp()))
    return result


def _direct(number: int | str | None, words: str = "今天还去商场吗", *, mention: str = RECEIVER) -> dict:
    event = _message(number, words)
    return dict(event, time=int(utcnow().timestamp()),
                message=[{"type": "at", "data": {"qq": mention}}, {"type": "text", "data": {"text": words}}])


async def _finish(ws, server, count: int) -> None:
    # Receiving heartbeat #count requires every prior frame on that socket to
    # finish; a processing counter alone increments *before* awaiting intake.
    await ws.send(json.dumps(_HEARTBEAT))
    await _seen(server, count)


async def _until(predicate) -> None:
    async with asyncio.timeout(2):
        while not predicate():
            await asyncio.sleep(.01)


@pytest.mark.usefixtures("manual_onebot_projection")
async def test_real_ws_two_clients_one_bound_send_and_no_owner_history(logged_in: TestEnv, monkeypatch) -> None:
    env = logged_in
    model = FixtureModel()
    provider = _enable(env, model)
    async with _listener(env, monkeypatch) as (server, uri, probe):
        await _bind(env, 0)
        # Unique unknown legacy and an archived @ could otherwise become prompt context.
        async with session_scope() as db:
            old = Window(id="win_old", title=f"onebot-synthetic:group:{GROUP}", actor_id=env.settings.actor_id,
                         subject_id=env.subject_id, persona_id=env.settings.persona_id, channel="onebot",
                         origin_status="unknown", visibility="group_scope")
            private = Window(id="win_private", title="private", actor_id=env.settings.actor_id,
                             subject_id=env.subject_id, persona_id=env.settings.persona_id,
                             channel="onebot", visibility="subject_private")
            db.add_all([old, private])
            await db.flush()
            for window in [old, private]:
                db.add(Message(id=f"msg_{window.id}", role="user", window_id=window.id,
                               sequence=1, text=f"never use {window.id}"))
        old_event = _direct(80, "永不发送给模型")
        # Seed through real application API, deliberately without reverse-WS eligibility.
        async with _real_http(env.app) as client:
            assert (await _send(client, old_event)).json()["status"] == "saved"
        assert await onebot_recovery.drain(env.app) == 1
        async with (
            websockets.connect(uri, additional_headers=_HEADERS) as ws1,
            websockets.connect(uri, additional_headers=_HEADERS) as ws2,
        ):
            inbound = _direct(81)
            await asyncio.gather(ws1.send(json.dumps(inbound)), ws2.send(json.dumps(inbound)))
            await asyncio.gather(_finish(ws1, server, 4), _finish(ws2, server, 4))
        assert model.input == ["今天还去商场吗"]
        assert list(provider.accepted.values()) == ["在呢，怎么啦？"]
        assert len(provider.calls) == 1
        assert await _fences() == [(provider.calls[0][1], "accepted")]
        events = (await _state(env))["events"]
        assert len(events) == 2 and all(row["at_self"] for row in events)
        async with session_scope() as db:
            assert await db.scalar(select(func.count(Turn.id))) == 0
            assert (await db.get(Message, "msg_win_old")).text == "never use win_old"
        assert set(probe.actions) == {"/get_login_info"}


@pytest.mark.parametrize("mode", ["missing_fixture", "not_test_env", "not_test_mode"])
async def test_default_and_production_never_enter_fixture(logged_in: TestEnv, monkeypatch, mode: str) -> None:
    env = logged_in
    model = FixtureModel()
    provider = _enable(env, model)
    async with _listener(env, monkeypatch) as (server, uri, _):
        await _bind(env, 0)
        if mode == "missing_fixture":
            env.app.state._onebot_fresh_group_fixture = None
        else:
            env.app.state.settings = replace(env.app.state.settings,
                **({"env": "prod"} if mode == "not_test_env" else {"test_mode": False}))
        async with websockets.connect(uri, additional_headers=_HEADERS) as ws:
            await ws.send(json.dumps(_direct(601)))
            await _finish(ws, server, 2)
        assert len((await _state(env))["events"]) == 1
        assert model.input == [] and provider.calls == [] and await _fences() == []


async def test_fresh_message_needs_one_actual_at_and_no_untrusted_context(logged_in: TestEnv, monkeypatch) -> None:
    env = logged_in
    model = FixtureModel(None)
    provider = _enable(env, model)
    async with _listener(env, monkeypatch) as (server, uri, _):
        await _bind(env, 0)
        old = dict(_direct(810), time=1_750_000_000)
        unknown_time = dict(_direct(811), time=None)
        future = dict(_direct(812), time=int(utcnow().timestamp()) + 180)
        missing = _direct(None)
        at_other = _direct(813, mention="9011009")
        typed = dict(_direct(814), message=f"@{RECEIVER} 你好")
        url = _direct(815, "http://synthetic.test")
        bare = _direct(816, " ")
        quote = _direct(817)
        quote["message"].append({"type": "reply", "data": {"id": 80}})
        alternate_group = dict(_direct(818), group_id=GROUP + 1)
        await _send(env.client, _recall(819))
        assert (await _send(env.client, _direct(820))).json()["status"] == "saved"
        async with session_scope() as db:
            db.add(IdempotencyKey(id="idem_seen_by_legacy", scope="connector:onebot:default",
                                 key=f"{RECEIVER}:822"))
        unrelated = [old, unknown_time, future, missing, at_other, typed, url, bare, quote,
                     alternate_group, _direct(819), _direct(820), _direct(822)]
        async with websockets.connect(uri, additional_headers=_HEADERS) as ws:
            for evt in unrelated + [_direct(821, "晚安")]:
                await ws.send(json.dumps(evt))
            await _finish(ws, server, len(unrelated) + 2)
        assert model.input == ["晚安"]  # voluntary silence, not forced by infrastructure
        assert provider.calls == [] and await _fences() == []
        assert all("body" not in row and "reply" not in row for row in (await _state(env))["events"])


@pytest.mark.parametrize("mutation", ["recall", "access", "rotate", "provider_mismatch", "lost_receipt"])
async def test_authority_and_no_retry_after_model_or_send(logged_in: TestEnv, monkeypatch, mutation: str) -> None:
    env = logged_in
    model = FixtureModel()
    model.release.clear()
    provider = _enable(env, model, lost_receipt=mutation == "lost_receipt",
                       pinned_account="9011005" if mutation == "provider_mismatch" else RECEIVER)
    async with _listener(env, monkeypatch) as (server, uri, probe):
        await _bind(env, 0)
        async with websockets.connect(uri, additional_headers=_HEADERS) as ws:
            original = _direct(750)
            await ws.send(json.dumps(original))
            await _until(lambda: bool(model.input))
            if mutation == "access":
                env.app.state.settings = replace(env.app.state.settings, access_mode="blacklist",
                                                 access_list=frozenset({str(SENDER)}))
            elif mutation == "rotate":
                result = await env.client.put("/v1/onebot/instances/default/recovery/binding",
                                             json={"expected_epoch": 1, "rotate_generation": True})
                assert result.json()["epoch"] == 2
            elif mutation == "recall":
                assert (await _send(env.client, _recall(750))).json()["status"] == "withdrawn"
            model.release.set()
            # A rotated socket may close at the end of the in-flight frame instead of reading another.
            if mutation == "rotate":
                async with asyncio.timeout(2):
                    await ws.wait_closed()
            else:
                await ws.send(json.dumps(original))
                await _finish(ws, server, 3)
        assert len(model.input) == 1
        if mutation in {"provider_mismatch", "lost_receipt"}:
            assert len(provider.calls) == 1
            assert len(provider.accepted) == (1 if mutation == "lost_receipt" else 0)
            expected = "delivery_unknown" if mutation == "lost_receipt" else "refused"
            assert await _fences() == [(provider.calls[0][1], expected)]
        else:
            assert not provider.calls and await _fences() == []
        assert set(probe.actions) == {"/get_login_info"}


@pytest.mark.parametrize(("settings", "drafted"), [
    ({"access_mode": "whitelist", "access_list": frozenset({str(SENDER)})}, True),
    ({"access_mode": "whitelist", "access_groups": frozenset({str(GROUP)})}, True),
    ({"access_mode": "whitelist"}, False),
    ({"access_mode": "blacklist", "access_list": frozenset({str(SENDER)})}, False),
])
async def test_fresh_mode_uses_existing_sender_and_group_policy(logged_in: TestEnv, monkeypatch,
                                                               settings: dict, drafted: bool) -> None:
    env = logged_in
    model = FixtureModel(None)
    _enable(env, model)
    async with _listener(env, monkeypatch) as (server, uri, _):
        env.app.state.settings = replace(env.app.state.settings, **settings)
        await _bind(env, 0)
        async with websockets.connect(uri, additional_headers=_HEADERS) as ws:
            await ws.send(json.dumps(_direct(981)))
            await _finish(ws, server, 2)
        assert bool(model.input) == drafted
        assert await _fences() == []


@pytest.mark.usefixtures("manual_onebot_projection")
async def test_rebind_never_makes_old_or_same_second_input_replayable(logged_in: TestEnv, monkeypatch) -> None:
    from ling.infra.models import OneBotRecoveryReceiver

    env = logged_in
    model = FixtureModel()
    async with _listener(env, monkeypatch) as (server, uri, _):
        await _bind(env, 0)
        assert (await _send(env.client, _direct(771))).json()["status"] == "saved"
        assert await onebot_recovery.drain(env.app) == 1
        path = "/v1/onebot/instances/default/recovery/binding"
        assert (await env.client.put(path, json={"expected_epoch": 1, "rotate_generation": True})).json()["epoch"] == 2
        async with session_scope() as db:
            bound = await db.get(OneBotRecoveryReceiver, (env.settings.actor_id, "default"))
            before = int(bound.updated_at.timestamp()) - 1
        provider = _enable(env, model, epoch=2)
        # Move the synthetic approval cutoff earlier deliberately; the persisted
        # epoch cutoff, not a mutable fixture setting, still rules out this event.
        existing = env.app.state._onebot_fresh_group_fixture
        env.app.state._onebot_fresh_group_fixture = replace(existing, cutover=datetime.fromtimestamp(before, tz=UTC))
        assert await _bind(env, 2) == 2
        async with websockets.connect(uri, additional_headers=_HEADERS) as ws:
            await ws.send(json.dumps(dict(_direct(770, "previous epoch time"), time=before)))
            await ws.send(json.dumps(_direct(771, "retimed from old account generation")))
            await ws.send(json.dumps(_direct(772)))
            await _finish(ws, server, 4)
        assert model.input == ["今天还去商场吗"]
        assert len(provider.accepted) == len(provider.calls) == 1


@pytest.mark.usefixtures("manual_onebot_projection")
async def test_cancel_after_provider_acceptance_leaves_consumed_fence(logged_in: TestEnv, monkeypatch) -> None:
    env = logged_in
    model = FixtureModel()

    class Cancellation(LocalReceiptProvider):
        async def accept_once(self, route: Receiver, nonce: str, text: str) -> bool:
            accepted = await super().accept_once(route, nonce, text)
            assert accepted
            raise asyncio.CancelledError  # abrupt loss of this in-flight task before recording receipt

    async with _listener(env, monkeypatch) as (server, uri, _):
        await _bind(env, 0)
        local = _enable(env, model)
        current = env.app.state._onebot_fresh_group_fixture
        provider = Cancellation(local.route)
        env.app.state._onebot_fresh_group_fixture = replace(current, egress=provider)
        inbound = _direct(770)
        # Explicit cancellation here rather than sending a fault to a live peer.
        # The exact verified handle entry is exercised via true sockets elsewhere.
        with pytest.raises(asyncio.CancelledError):
            await server.handle_raw(json.dumps(inbound), recovery_transport_verified=True, recovery_connection_epoch=1)
        assert len(provider.accepted) == 1
        nonce = provider.calls[0][1]
        assert await _fences() == [(nonce, "reserved")]
        assert await onebot_recovery.drain(env.app) == 1
        async with websockets.connect(uri, additional_headers=_HEADERS) as ws:
            await ws.send(json.dumps(inbound))
            await _finish(ws, server, 3)
        assert model.input == ["今天还去商场吗"]
        assert len(provider.calls) == 1 and await _fences() == [(nonce, "reserved")]


@pytest.mark.parametrize(("first", "second", "accepted"), [
    (991, "0991", 1),
    ("0991", 991, 0),
    (991, "991", 1),
    ("991", 991, 1),
    (-991, "-0991", 1),
    ("-0991", -991, 0),
    (-991, "-991", 1),
    ("-991", -991, 1),
    (0, "-0", 1),
    ("-0", 0, 0),
    ("-00", "00", 0),
])
async def test_one_numeric_identity_cannot_be_respelled(logged_in: TestEnv, monkeypatch,
                                                       first: int | str, second: int | str, accepted: int) -> None:
    env = logged_in
    model = FixtureModel()
    provider = _enable(env, model)
    async with _listener(env, monkeypatch) as (server, uri, _):
        await _bind(env, 0)
        async with websockets.connect(uri, additional_headers=_HEADERS) as ws:
            await ws.send(json.dumps(_direct(first, "第一次写法")))
            await ws.send(json.dumps(_direct(second, "第二次写法")))
            await _finish(ws, server, 3)
            assert model.input == (["第一次写法"] if accepted else [])
            assert len(provider.calls) == len(provider.accepted) == len(await _fences()) == accepted
            await ws.send(json.dumps(_direct(995, "另一条正常消息")))
            await _finish(ws, server, 5)
            assert model.input[-1] == "另一条正常消息"
            assert len(provider.accepted) == accepted + 1


@pytest.mark.usefixtures("manual_onebot_projection")
async def test_earlier_padded_archive_recall_and_ordinary_claim_are_ambiguous(logged_in: TestEnv, monkeypatch) -> None:
    env = logged_in
    model = FixtureModel()
    provider = _enable(env, model)
    async with _listener(env, monkeypatch) as (server, uri, _):
        await _bind(env, 0)
        assert (await _send(env.client, _direct("000981"))).json()["status"] == "saved"
        assert (await _send(env.client, dict(_recall(982), message_id="-0982"))).json()["status"] == "withdrawn"
        assert await onebot_recovery.drain(env.app) == 1
        async with session_scope() as db:
            db.add(IdempotencyKey(id="idem_group_padded_alias", scope="connector:onebot:default",
                                 key=f"{RECEIVER}:0983"))
        async with websockets.connect(uri, additional_headers=_HEADERS) as ws:
            for numeric in (981, -982, 983, 984):
                await ws.send(json.dumps(_direct(numeric, f"这条的测试序号是{abs(numeric)}")))
            await _finish(ws, server, 5)
        assert model.input == ["这条的测试序号是984"]
        assert len(provider.accepted) == len(await _fences()) == 1


async def test_event_time_equal_to_cutover_is_not_proven_fresh(logged_in: TestEnv, monkeypatch) -> None:
    env = logged_in
    model = FixtureModel()
    provider = _enable(env, model)
    async with _listener(env, monkeypatch) as (server, uri, _):
        await _bind(env, 0)
        cutover = int(utcnow().timestamp())
        fixture = env.app.state._onebot_fresh_group_fixture
        env.app.state._onebot_fresh_group_fixture = replace(fixture, cutover=datetime.fromtimestamp(cutover, tz=UTC))
        async with websockets.connect(uri, additional_headers=_HEADERS) as ws:
            await ws.send(json.dumps(dict(_direct(982, "不能同秒触发"), time=cutover)))
            await _finish(ws, server, 2)
            assert model.input == [] and provider.calls == []
            await _past_second(cutover)
            await ws.send(json.dumps(_direct(983, "确认此后才触发")))
            await _finish(ws, server, 4)
        assert model.input == ["确认此后才触发"] and len(provider.accepted) == 1
