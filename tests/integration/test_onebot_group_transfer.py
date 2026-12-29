"""Only the verified route takes new group work. History and pending operations stay put."""

from __future__ import annotations

import asyncio
from datetime import timedelta

import pytest
from sqlalchemy import select

from ling.infra.db import session_scope
from ling.infra.group_routing import permitted
from ling.infra.models import (
    ConnectorInstance,
    DeliveryReceiptRow,
    GroupAssignment,
    GroupTransfer,
    Message,
    Operation,
    utcnow,
)
from ling.infra.onebot_identity import account_digest
from ling.kernel import onebot_readiness
from tests.integration.test_group_directory import _pair
from tests.integration.test_group_routing import _bot, _in

pytestmark = pytest.mark.w0_web
ROOT = "/v1/onebot/instances/default/handover"


async def _two(env, monkeypatch):
    gid, a, b = await _pair(env)
    status = {"default": True, "other": True}
    runtime = env.app.state.connector_runtime
    bots = []
    for key in status:
        connector, _ = _bot(key == "other")
        connector._ling_config_generation = 0

        async def login(*, refresh, key=key, connector=connector):
            assert refresh
            return connector.configured_account_id if status[key] else None

        monkeypatch.setattr(connector, "verified_recovery_receiver", login)
        monkeypatch.setitem(runtime._instances, ("onebot", key), {"onebot_connector": connector})
        runtime._publish("onebot", key, {"onebot_connector": connector})
        bots.append(connector)

    async def direct(receipt, group):
        assert group == "97888"
        return "ready" if status[receipt.instance] else "unconfirmed"

    monkeypatch.setattr(onebot_readiness, "_request_direct", direct)
    return gid, a, b, bots[0], bots[1], status


async def _inspect(env, gid):
    result = await env.client.post(f"{ROOT}/{gid}/inspect", json={"target": "other"})
    assert result.status_code == 200, result.text
    return result.json()


async def _apply(env, gid, action, token=None, *, ok=True):
    if not token:
        token = (await _inspect(env, gid))["token"]
    result = await env.client.put(f"{ROOT}/{gid}", json={"target": "other", "token": token, "action": action})
    assert result.status_code == (200 if ok else 409), result.text
    return result.json()


async def test_prepare_receives_without_acting_then_moves_primary_and_preserves_receipts(logged_in, monkeypatch):
    env = logged_in
    gid, a, b, first, second, status = await _two(env, monkeypatch)
    assert (await env.client.get(ROOT)).json()["groups"] == [{"id": gid, "number": "97888", "state": None}]
    assert (await _in(env, first, 300))["decision"] == "deferred_attention"
    async with session_scope() as db:
        for op, state in (("wait", "uncertain"), ("done", "succeeded")):
            db.add(Operation(id=op, actor_id=env.settings.actor_id, kind="delivery", state=state,
                payload={"window_ref": "onebot-loop:group:97888", "target_instance_id": "default",
                         "onebot_account": account_digest("100001")}))
        db.add(DeliveryReceiptRow(id="r", channel="onebot", state="sent", operation_id="done",
                                  platform_message_id="390"))
    check = await _inspect(env, gid)
    assert check["source"]["last_send"] and check["source"]["pending"] == ["wait"]
    assert check["source"]["last_received"] and not check["target"]["first_received"]
    assert not check["target"]["last_send"] and check["target"]["issue"] == "waiting"
    assert not check["target"]["private_verified"]
    ready = await _apply(env, gid, "prepare", check["token"])
    assert ready["primary"] == a and ready["transition"]["state"] == "preparing"
    assert await _apply(env, gid, "prepare", check["token"]) == ready
    await _apply(env, gid, "activate", check["token"], ok=False)
    await _apply(env, gid, "activate", ok=False)
    assert (await _in(env, second, 301, "[CQ:at,qq=100002] 在吗"))["decision"] == "record_only"
    assert (await _in(env, first, 302))["decision"] == "deferred_attention"
    check = await _inspect(env, gid)
    assert check["target"]["ready"] and check["target"]["last_received"] and check["target"]["held"]
    status["other"] = False
    await _apply(env, gid, "activate", check["token"], ok=False)
    status["other"] = True
    done, retry = await asyncio.gather(*(_apply(env, gid, "activate", check["token"]) for _ in range(2)))
    assert done == retry and done["primary"] == b and done["transition"]["state"] == "active"
    assert done["boundaries"][0]["pending"] == ["wait"] and done["boundaries"][0]["unread"] > 0
    future = utcnow() + timedelta(seconds=2)
    assert (await _in(env, second, 303, at=future))["decision"] == "deferred_attention"
    assert (await _in(env, first, 304, "[CQ:at,qq=100001] 旧端", at=future))["decision"] == "record_only"
    async with session_scope() as db:
        assert not await permitted(db, a) and await permitted(db, b)
        assert (await db.get(Operation, "wait")).state == "uncertain"
        assert (await db.get(DeliveryReceiptRow, "r")).operation_id == "done"
        assert len(list(await db.scalars(select(GroupTransfer)))) == 2
        assert len(list(await db.scalars(select(GroupAssignment).where(GroupAssignment.ended_at.is_(None))))) == 1
        assert all(not row.seen_at for row in await db.scalars(select(Message)))
    back = await _apply(env, gid, "release")
    assert back["transition"]["state"] == "released" and back["primary"] == b


async def test_break_before_make_keeps_gap_and_can_pause_and_restore(logged_in, monkeypatch):
    env = logged_in
    gid, a, b, first, second, status = await _two(env, monkeypatch)
    stopped = await _apply(env, gid, "disconnect")
    assert stopped["primary"] is None and stopped["transition"]["gap_start"]
    instant = utcnow()
    assert (await _in(env, first, 400))["decision"] == "record_only"
    assert (await _in(env, second, 401))["decision"] == "record_only"
    status["default"] = False
    paused = await _apply(env, gid, "restore")
    assert paused["transition"]["state"] == "paused" and not paused["primary"]
    status["default"] = True
    restored = await _apply(env, gid, "restore")
    assert restored["transition"]["gap_end"] and restored["primary"] == a
    assert (await _in(env, first, 402, at=instant))["decision"] == "record_only"
    assert (await _in(env, first, 403, at=utcnow() + timedelta(seconds=2)))["decision"] == "deferred_attention"
    async with session_scope() as db:
        (await db.get(ConnectorInstance, ("onebot", "other"))).enabled = False
    await _apply(env, gid, "release", ok=False)


async def test_transfer_during_part_keeps_late_confirmation_and_blocks_next_part(logged_in, monkeypatch):
    from dataclasses import replace

    from ling.capabilities.onebot_ipc_effects import Source, once
    from ling.contracts.v1 import DeliveryReceipt, DeliveryState
    from ling.ports.channel import ChannelError, ChannelErrorKind, OutboundMessage

    env = logged_in
    gid, _, b, first, second, _ = await _two(env, monkeypatch)
    await _apply(env, gid, "prepare")
    await _in(env, second, 888)
    sent, done = asyncio.Event(), asyncio.Event()
    calls = []

    async def send(msg):
        calls.append(msg.operation_id)
        sent.set()
        await done.wait()
        return DeliveryReceipt(receipt_id="r", operation_id=msg.operation_id, channel="onebot", state=DeliveryState.sent,
                               observed_at=utcnow(), platform_message_id="101")

    monkeypatch.setattr(first, "send", send)
    operation = OutboundMessage(operation_id="op_part", window_ref="onebot-loop:group:97888", is_group=True, text="甲")
    proof = Source(env.settings.actor_id, env.subject_id, "reply", "plan_1", 1)
    task = asyncio.create_task(once(first, operation, proof, settings=env.settings))
    try:
        await asyncio.wait_for(sent.wait(), timeout=3)
        receipt = await _apply(env, gid, "activate")
        assert receipt["primary"] == b
        assert receipt["boundaries"][0]["pending"] == ["op_part"]
    finally:
        done.set()
        await task
    replay = await once(first, operation, proof, settings=env.settings)
    assert replay.platform_message_id == "101"
    with pytest.raises(ChannelError) as exc:
        await once(first, replace(operation, operation_id="op_next", text="乙"), replace(proof, part=2),
                   settings=env.settings)
    assert exc.value.kind == ChannelErrorKind.unauthorized and calls == ["op_part"]


async def test_other_group_unchanged_and_disabled_instance_can_be_replaced(logged_in, monkeypatch):
    from ling.infra.group_routing import claimable_effect

    env = logged_in
    gid, _, b, first, second, status = await _two(env, monkeypatch)
    await _apply(env, gid, "disconnect")
    async with session_scope() as db:
        (await db.get(ConnectorInstance, ("onebot", "default"))).enabled = False
        assert await claimable_effect(db, actor=env.settings.actor_id, instance="other", reference="second:group:222")
        assert not await claimable_effect(db, actor=env.settings.actor_id, instance="other", reference="second:group:97888")
    status["default"] = False
    first._ling_runtime_active = False
    await _in(env, second, 1000)
    done = await _apply(env, gid, "activate")
    assert done["primary"] == b and done["transition"]["gap_end"]


async def test_first_target_group_sample_is_already_receive_only_and_cannot_bypass_by_manual_api(logged_in, monkeypatch):
    from ling.infra.group_identity import current_group
    from tests.integration.test_platform_window_identity import _install_slots, _route

    env = logged_in
    await _install_slots()
    a, _ = await _route(env, account="100001")
    async with session_scope() as db:
        gid = (await current_group(db, a)).id
    runtime = env.app.state.connector_runtime
    for i, key in enumerate(("default", "other")):
        bot, fake = _bot(i == 1)

        async def login(*, refresh, bot=bot):
            return bot.configured_account_id

        monkeypatch.setattr(bot, "verified_recovery_receiver", login)
        monkeypatch.setitem(runtime._instances, ("onebot", key), {"onebot_connector": bot})
        runtime._publish("onebot", key, {"onebot_connector": bot})

    async def direct(*args):
        return "ready"

    monkeypatch.setattr(onebot_readiness, "_request_direct", direct)
    initial = await _inspect(env, gid)
    assert not initial["target"]["window"]
    await _apply(env, gid, "prepare", initial["token"])
    second = runtime.connector("onebot", "other")
    sample = await _in(env, second, 900, "[CQ:at,qq=100002] 新入口")
    assert sample["decision"] == "record_only"
    after = await _inspect(env, gid)
    b = after["target"]["window"]
    assert b and after["target"]["ready"] and (await env.client.get(f"/v1/groups/{gid}")).json()["primary"] == a
    physical = (await env.client.get(f"/v1/sessions/{b}")).json()
    assert "只留档" in physical["send_unavailable_reason"]
    result = await env.client.post(f"/v1/sessions/{b}/send", json={"text": "本次仅留档", "client_message_id": "held-test"})
    assert result.status_code == 409, result.text
    assert all(call["action"] == "get_group_info" for call in fake.sent)
    assert (await _apply(env, gid, "activate"))["primary"] == b


async def test_stale_receiver_does_not_claim_event_for_active_generation(logged_in, monkeypatch):
    import json

    from ling.kernel.inbound_intake import process_inbound_payload
    from tests.integration.test_onebot_loop import _event_body

    env = logged_in
    gid, _, _, first, second, _ = await _two(env, monkeypatch)
    first._ling_config_generation = 17
    result = await process_inbound_payload(env.app, first, json.loads(_event_body(
        message_type="group", sub_type="normal", group_id=97888, user_id=23001, message_id=502,
        self_id=100001, message="今天有薄荷吗？",
    )), trusted_instance_key=("onebot", "default"))
    assert not result["accepted"] and result["reason"] == "instance_generation_changed"
    first._ling_config_generation = 0
    assert (await _in(env, first, 502, "今天有薄荷吗？"))["decision"] == "deferred_attention"
    assert (await _inspect(env, gid))["source"]["stale_inputs"] == 1
