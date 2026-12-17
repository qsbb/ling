"""The conversation can remember only the confirmed prefix of a private reply."""

from __future__ import annotations

import pytest
from sqlalchemy import select

from ling import worker
from ling.capabilities.chunking import plan_parts
from ling.domains.goals import delivery_reconcile
from ling.infra.db import session_scope
from ling.infra.models import Message, Operation, Turn, Window
from tests.integration.conftest import TestEnv
from tests.integration.test_memory_gist_retrieval import render
from tests.integration.test_memory_policy import _publish
from tests.integration.test_outbound_delivery_hardening import (
    _bind,
    _event_body,
    _FakeOneBot,
    _HangingCoordinator,
    _install,
    _post,
    _post_with_text,
)

pytestmark = pytest.mark.w0_web

USER = "我去给你选几张照片。"
FIRST = "我想看青瓷小船。"
SECOND = "还有那排橙色纸伞。"
BODY = FIRST + "\n\n" + SECOND


async def origin(result: dict) -> str:
    async with session_scope() as db:
        return (await db.get_one(Turn, result["turn_id"])).window_id


async def history(env: TestEnv, window_id: str, *, first: bool, second: bool) -> None:
    _, text = await render(env, window_id, "你之前说了些什么？")
    assert USER in text
    assert (FIRST in text) is first
    assert (SECOND in text) is second


async def test_redelivery_keeps_only_the_confirmed_prefix_until_success(logged_in: TestEnv) -> None:
    env = logged_in
    fake = _FakeOneBot(fail_sends={2})
    _install(env, fake)
    await _bind(env)
    await _publish(env, {"memory": {"gist_mode": "active"}})
    assert plan_parts(BODY, is_group=False) == [FIRST, SECOND]
    result, router = await _post_with_text(env, BODY, USER, message_id=865)
    assert not result["delivered"] and result["parts_sent"] == 1 and fake.texts() == [FIRST, SECOND]
    window_id = await origin(result)
    await history(env, window_id, first=True, second=False)

    async with session_scope() as db:
        row = (await db.scalars(select(Message).where(Message.role == "actor", Message.window_id == window_id))).one()
        assert row.text == FIRST and row.delivery_confirmed_at
        assert row.pending_group_delivery and SECOND not in row.pending_group_delivery
        message_id, confirmed_at = row.id, row.delivery_confirmed_at

    again = await _post(env, _event_body(USER, message_id=865))
    assert again["delivered"] and fake.texts() == [FIRST, SECOND, SECOND]
    assert router.generation_calls == 1
    await history(env, window_id, first=True, second=True)
    async with session_scope() as db:
        row = await db.get_one(Message, message_id)
        assert FIRST in row.text and SECOND in row.text
        assert row.delivery_confirmed_at == confirmed_at and row.pending_group_delivery is None


@pytest.mark.parametrize("interruption", ["none", "refused", "not_written", "withdrawn"])
async def test_after_timeout_only_acknowledged_words_reach_the_next_prompt(
    logged_in: TestEnv, monkeypatch: pytest.MonkeyPatch, interruption: str,
) -> None:
    from ling.capabilities import onebot_ipc_effects
    from ling.capabilities.onebot_ipc_wire import WriteBlocked
    from ling.infra.models import OneBotEffectAttempt
    from ling.kernel import bridge
    from ling.ports.channel import ChannelErrorKind

    env = logged_in
    interrupted = interruption != "none"
    blocked = interruption in {"not_written", "withdrawn"}
    fake = _FakeOneBot(fail_sends={2} if interruption == "refused" else set())
    connector = _install(env, fake)
    connector._ling_instance_key = ("onebot", "default")
    monkeypatch.setattr(onebot_ipc_effects, "get_settings", lambda: env.settings)
    original_send = connector.send
    prevent = blocked

    async def send(message):
        nonlocal prevent
        if message.text == SECOND and prevent:
            prevent = False
            raise WriteBlocked(ChannelErrorKind.unauthorized, "写入前中断")
        return await original_send(message)

    monkeypatch.setattr(connector, "send", send)
    await _bind(env)
    await _publish(env, {"memory": {"gist_mode": "active"}})
    env.app.state.bridge_coordinator = _HangingCoordinator()
    monkeypatch.setattr(bridge, "TURN_WAIT_TIMEOUT_SECONDS", 0.2)
    monkeypatch.setattr(worker, "get_settings", lambda: env.settings)
    monkeypatch.setattr("ling.config.get_settings", lambda: env.settings)

    async def resolve(channel, ref, **kwargs):
        assert channel == "onebot" and ref and (not kwargs or kwargs["instance_key"] == connector._ling_instance_key)
        return connector

    async def no_wait(_seconds):
        pass

    monkeypatch.setattr(worker, "_group_reply_connector", resolve)
    monkeypatch.setattr(delivery_reconcile, "_pause", no_wait)
    result = await _post(env, _event_body(USER, message_id=866))
    assert result["accepted"] and not result["delivered"] and not fake.sent
    turn_id = result["turn_id"]
    async with session_scope() as db:
        turn = await db.get_one(Turn, turn_id)
        turn.state = "stopped"
        user = (await db.scalars(select(Message).where(Message.turn_id == turn.id, Message.role == "user"))).one()
        window = await db.get_one(Window, user.window_id)
        window_id = window.id
        db.add(Message(
            id="timeout_draft", role="actor", window_id=window.id, turn_id=turn.id, attempt=turn.attempt,
            sequence=user.sequence + 1, origin="model_inference", text=BODY, state="stopped",
        ))
        pending = (await db.scalars(select(Operation).where(Operation.kind == "delivery.pending"))).one()
        assert pending.payload["reply_attempt"] == turn.attempt and pending.payload["reply_window_id"] == window.id

    await history(env, window_id, first=False, second=False)
    await worker.handle_delivery_reconcile({})
    assert fake.texts() == ([FIRST] if blocked else [FIRST, SECOND])
    await history(env, window_id, first=True, second=not interrupted)
    async with session_scope() as db:
        states = list(await db.scalars(select(OneBotEffectAttempt.state)))
        status = await db.get_one(Operation, pending.id)
        second_state = "not_written" if blocked else "refused" if interrupted else "confirmed"
        assert sorted(states) == sorted(["confirmed", second_state]), (states, status.detail)
        assert status.state == ("proposed" if blocked else "failed" if interrupted else "succeeded"), status.detail
        if interruption == "withdrawn":
            (await db.get_one(Message, user.id)).memory_hidden_at = status.created_at
    await worker.handle_delivery_reconcile({})
    assert fake.texts() == ([FIRST] if interruption == "withdrawn" else [FIRST, SECOND])
    async with session_scope() as db:
        draft = await db.get_one(Message, "timeout_draft")
        if interruption in {"refused", "withdrawn"}:
            assert draft.text == FIRST and draft.pending_group_delivery and SECOND not in draft.pending_group_delivery
            assert (await db.get_one(Operation, pending.id)).state == "failed"
            assert len(list(await db.scalars(select(Operation.id).where(Operation.kind == "delivery")))) == 2
            return
    await history(env, window_id, first=True, second=True)
    async with session_scope() as db:
        assert (await db.get_one(Turn, turn_id)).state == "stopped"
        draft = await db.get_one(Message, "timeout_draft")
        assert draft.delivery_confirmed_at and draft.pending_group_delivery is None
    pin = await env.client.post("/v1/memory/pin", json={"window_id": window_id, "message_id": "timeout_draft"})
    assert pin.status_code == 200
    async with session_scope() as db:
        (await db.get_one(Turn, turn_id)).attempt += 1
    await history(env, window_id, first=False, second=False)
    assert (await env.client.post(
        "/v1/memory/pin", json={"window_id": window_id, "message_id": "timeout_draft"},
    )).status_code == 404


@pytest.mark.parametrize(("failed", "invalid"), [
    (1, ""), (2, ""), (2, "digest"), (2, "message"), (2, "attempt"), (2, "withdrawn"),
])
async def test_worker_can_confirm_the_same_private_part_without_resending(
    logged_in: TestEnv, monkeypatch: pytest.MonkeyPatch, failed: int, invalid: str,
) -> None:
    from unittest.mock import AsyncMock

    from ling.contracts.v1 import DeliveryState
    from tests.integration.test_outbound_delivery_hardening import _FakeReconcileConnector

    env = logged_in
    fake = _FakeOneBot(fail_sends={failed}, retcode=1200)
    sender = _install(env, fake)
    sender._ling_instance_key = ("onebot", "default")
    await _bind(env)
    await _publish(env, {"memory": {"gist_mode": "active"}})
    monkeypatch.setattr(worker, "get_settings", lambda: env.settings)
    monkeypatch.setattr("ling.config.get_settings", lambda: env.settings)
    monkeypatch.setattr(delivery_reconcile, "RECONCILE_PAUSE_SECONDS", 0)
    result, _ = await _post_with_text(env, BODY, USER, message_id=867)
    assert not result["delivered"] and result["parts_sent"] == failed - 1
    assert fake.texts() == [FIRST, SECOND][:failed]
    window_id = await origin(result)
    if not invalid:
        await history(env, window_id, first=failed == 2, second=False)
    async with session_scope() as db:
        op = (await db.scalars(select(Operation).where(
            Operation.kind == "delivery", Operation.state == "uncertain",
        ))).one()
        row = (await db.scalars(select(Message).where(
            Message.role == "actor", Message.window_id == window_id,
        ))).one()
        op.payload = {**op.payload, "reconcile_next_at": None}
        if invalid == "digest":
            op.payload = {**op.payload, "text_digest": "different"}
        if invalid == "message":
            op.payload = {**op.payload, "reply_message_id": "another_message"}
        if invalid == "attempt":
            op.payload = {**op.payload, "reply_attempt": row.attempt + 1}
        if invalid == "withdrawn":
            from ling.infra.models import utcnow

            row.retracted_at = utcnow()
        operation_id, key = op.id, row.id
    reader = _FakeReconcileConnector(DeliveryState.delivered)
    reader._ling_instance_key = sender._ling_instance_key
    reader.configured_account_id = sender.configured_account_id
    monkeypatch.setattr(worker, "_group_reply_connector", AsyncMock(return_value=reader))
    await worker.handle_delivery_reconcile({})
    assert [item.operation_id for item in reader.queried] == [operation_id]
    assert fake.texts() == [FIRST, SECOND][:failed]
    async with session_scope() as db:
        assert (await db.get_one(Operation, operation_id)).state == "succeeded"
        row = await db.get_one(Message, key)
        assert row.delivery_confirmed_at
        assert (SECOND in row.text) is (failed == 2 and not invalid)
    await history(env, window_id, first=invalid != "withdrawn", second=failed == 2 and not invalid)


@pytest.mark.parametrize("retry", [False, True])
async def test_finishing_a_reply_cannot_invalidate_an_existing_user_memory(
    logged_in: TestEnv, monkeypatch: pytest.MonkeyPatch, retry: bool,
) -> None:
    from ling.infra.gist_privacy import available_batch
    from ling.infra.models import MemoryGistBatch, OutboxEvent
    from tests.integration.test_memory_gists import RAW, TITLE, Router, latest

    env = logged_in
    fake = _FakeOneBot(fail_sends={2} if retry else set())
    _install(env, fake)
    await _bind(env)
    await _publish(env, {"memory": {"gist_mode": "active"}})
    result, router = await _post_with_text(env, BODY, RAW, message_id=869)
    window_id = await origin(result)
    assert result["delivered"] is not retry and fake.texts() == [FIRST, SECOND]
    async with session_scope() as db:
        event = (await db.scalars(select(OutboxEvent).where(OutboxEvent.topic == "memory.extract"))).one()
        assert event.payload["window_id"] == window_id and event.payload["read_confirmed_reply"]
    await worker.handle_memory_extract(event.payload)
    proposals = Router()
    monkeypatch.setattr(worker, "_MEMORY_ROUTER", proposals)
    payload = await latest()
    await worker.handle_memory_gist(payload)
    observed = [m["text"] for m in proposals.calls[0]["messages"]]
    assert observed[0] == RAW

    async def still_visible():
        async with session_scope() as db:
            assert await db.scalar(select(MemoryGistBatch.id).where(
                MemoryGistBatch.id == payload["batch_id"], available_batch(),
            ))
        graph = await env.client.get("/v1/memory/graph?part=events")
        assert graph.status_code == 200 and TITLE in graph.text and RAW not in graph.text

    await still_visible()
    if retry:
        assert all(SECOND not in text for text in observed)
        again = await _post(env, _event_body(RAW, message_id=869))
        assert again["delivered"] and fake.texts() == [FIRST, SECOND, SECOND]
        assert router.generation_calls == 1
        await still_visible()
    assert observed == ([RAW] if retry else [RAW, BODY])
    async with session_scope() as db:
        user = (await db.scalars(select(Message).where(
            Message.window_id == window_id, Message.role == "user",
        ))).one()
        user.text = "改过的内容"
        await db.flush()
        assert await db.scalar(select(MemoryGistBatch.id).where(
            MemoryGistBatch.id == payload["batch_id"], available_batch(),
        )) is None
