"""QQ 文字回执与同一段附带的消息表态各有证据。"""

import httpx
import pytest
from sqlalchemy import select

from ling.capabilities.delivery import DeliveryService
from ling.capabilities.onebot_ipc_effects import _encode_receipt, _recover
from ling.contracts.v1 import EmojiLikeAction, PokeAction
from ling.inbound_diagnostics import publish_inbound
from ling.infra.db import session_scope
from ling.infra.models import IdempotencyKey, OneBotEffectAttempt, Operation
from ling.infra.security import new_id
from ling.ports.channel import OutboundMessage
from tests.integration.test_onebot_loop import (
    CFG,
    GROUP,
    QQ_USER,
    FakeOneBot,
    _bind,
    _event_body,
    _install,
    _LongReplyRouter,
    _post,
)

pytestmark = pytest.mark.usefixtures("enabled_group_replies")


class _Peer(FakeOneBot):
    def __init__(self, result, *, retcode=0):
        super().__init__()
        self.result = result
        self.retcode = retcode

    async def handler(self, request):
        response = await super().handler(request)
        if request.url.path == "/set_msg_emoji_like":
            return httpx.Response(200, json={
                "status": "failed" if self.retcode else "ok",
                "retcode": self.retcode, "data": self.result, "wording": "不可公开的错误原文",
            })
        return response


@pytest.mark.parametrize(("data", "expected"), [
    ({"result": 0, "errMsg": ""}, {"status": "accepted"}),
    ({"result": False}, {"status": "rejected"}),
    ({"result": 17, "errMsg": "不可公开的错误原文"}, {"status": "rejected", "code": 17}),
    (None, {"status": "uncertain"}),
])
async def test_group_text_and_reaction_have_independent_receipts(logged_in, monkeypatch, data, expected):
    peer = _Peer(data)
    _install(logged_in, peer)
    await _bind(logged_in)
    router = _LongReplyRouter(
        logged_in.app.state.router, long_text="<<<REACT>>>777:👍<<<REACT/>>><<<REPLY>>>收到啦<<<REPLY/>>>",
    )
    monkeypatch.setattr(logged_in.app.state, "router", router)
    message = "[CQ:at,qq=10001] 看到了吗"
    event = _event_body(message_type="group", group_id=int(GROUP), message=message, raw_message=message)
    result = (await _post(logged_in, event)).json()
    assert result["delivered"] and result["parts_sent"] == 1
    assert (await _post(logged_in, event)).json()["duplicate"]
    assert [item["action"] for item in peer.sent] == ["send_group_msg", "set_msg_emoji_like"]
    assert peer.sent[1]["body"] == {"message_id": 777, "emoji_id": "76", "set": True}
    async with session_scope() as session:
        op = (await session.scalars(select(Operation).where(Operation.kind == "delivery"))).one()
        assert op.state == "succeeded" and op.payload["emoji_likes"] == [expected]
        assert bool(op.payload["delivered_actions"]) is (expected["status"] == "accepted")
    report = await logged_in.client.get("/v1/logs/inbound")
    assert report.status_code == 200 and "不可公开" not in report.text
    entry = next(r for r in report.json()["items"] if r["current"].get("turn_id") == result["turn_id"])
    assert entry["current"]["status"] == "delivered"
    assert entry["emoji_likes"] == [expected]


@pytest.mark.parametrize(("data", "state", "status"), [
    ({"result": True}, "succeeded", "accepted"),
    ({"result": 0, "ok": False}, "failed", "rejected"),
    ({"result": 0, "errMsg": "模拟错误"}, "failed", "rejected"),
    ({"result": "0"}, "uncertain", "uncertain"),
    ({}, "uncertain", "uncertain"),
])
async def test_reaction_only_must_not_infer_success_from_the_envelope(logged_in, data, state, status):
    peer = _Peer(data)
    connector = _install(logged_in, peer)
    async with session_scope() as session:
        service = DeliveryService(session)
        kwargs = dict(
            connector=connector, actor_id=logged_in.settings.actor_id, subject_id=logged_in.subject_id,
            plan_id="plan_reaction", part_ordinal=1,
            message=OutboundMessage(
                operation_id="op_like", window_ref=f"{CFG.instance_id}:group:{GROUP}", text="", is_group=True,
                actions=[EmojiLikeAction(message_ref="802", emoji_id="👍")],
            ),
        )
        result = await service.deliver(**kwargs)
        assert result.state == state
        operation = await session.get(Operation, result.operation_id)
        assert operation.payload["emoji_likes"] == [{"status": status}]
        assert bool(operation.payload["delivered_actions"]) is (state == "succeeded")
        if state == "uncertain":
            again = await service.deliver(**kwargs)
            assert again.skipped and not again.delivered
    assert [item["action"] for item in peer.sent] == ["set_msg_emoji_like"]


async def test_failed_reaction_does_not_repeat_a_successful_poke(logged_in):
    peer = _Peer({"result": 77})
    connector = _install(logged_in, peer)
    async with session_scope() as session:
        service = DeliveryService(session)
        message = OutboundMessage(
            operation_id="op_pair", window_ref=f"{CFG.instance_id}:group:{GROUP}", text="", is_group=True,
            actions=[PokeAction(target_user_ref=QQ_USER), EmojiLikeAction(message_ref="802", emoji_id="👍")],
        )
        for duplicate in (False, True):
            result = await service.deliver(
                connector=connector, message=message, actor_id=logged_in.settings.actor_id,
                subject_id=logged_in.subject_id, plan_id="plan_pair", part_ordinal=1,
            )
            assert result.state == "failed" and result.skipped is duplicate
        op = (await session.scalars(select(Operation).where(Operation.kind == "delivery"))).one()
        assert op.payload["delivered_actions"] == [{"target_user_ref": QQ_USER, "group_id": GROUP}]
    assert [item["action"] for item in peer.sent] == ["send_poke", "set_msg_emoji_like"]


@pytest.mark.parametrize("failure", ["read_timeout", "http_503"])
async def test_lost_http_reaction_receipt_is_not_replayed(logged_in, failure):
    class LostResponse(FakeOneBot):
        async def handler(self, request):
            await super().handler(request)
            if failure == "read_timeout":
                raise httpx.ReadTimeout("timed out", request=request)
            return httpx.Response(503)

    peer = LostResponse()
    connector = _install(logged_in, peer)
    async with session_scope() as session:
        service = DeliveryService(session)
        for duplicate in (False, True):
            result = await service.deliver(
                connector=connector, actor_id=logged_in.settings.actor_id, subject_id=logged_in.subject_id,
                plan_id="plan_lost", part_ordinal=1,
                message=OutboundMessage(
                    operation_id="op_lost", window_ref=f"{CFG.instance_id}:group:{GROUP}", text="", is_group=True,
                    actions=[EmojiLikeAction(message_ref="802", emoji_id="👍")],
                ),
            )
            assert result.state == "uncertain" and result.skipped is duplicate
        operation = await session.get(Operation, result.operation_id)
        expected = {"status": "uncertain"}
        if failure == "http_503":
            expected["code"] = 503
        assert operation.payload["emoji_likes"] == [expected]
    assert [item["action"] for item in peer.sent] == ["set_msg_emoji_like"]


async def test_only_a_verified_null_contract_can_accept_an_explicit_null(logged_in):
    from ling.capabilities.qq_catalog import observe_version

    class SnowPeer(_Peer):
        async def handler(self, request):
            if request.url.path == "/get_version_info":
                return httpx.Response(200, json={"status": "ok", "retcode": 0, "data": {
                    "app_name": "SnowLuma", "app_version": "2.4.2-node", "protocol_version": "v11",
                }})
            if request.url.path == "/set_msg_emoji_like" and self.sent:
                return httpx.Response(200, json={"status": "ok", "retcode": 0})
            return await super().handler(request)

    connector = _install(logged_in, SnowPeer(None))
    assert await observe_version(connector) == "snowluma-2.4.2"
    message = OutboundMessage(
        operation_id="op_snow", window_ref=f"{CFG.instance_id}:group:{GROUP}", text="", is_group=True,
        actions=[EmojiLikeAction(message_ref="802", emoji_id="👍")],
    )
    accepted = await connector.send(message)
    assert accepted.actions and accepted.emoji_likes[0].status == "accepted"
    missing = await connector.send(message)
    assert not missing.actions and missing.emoji_likes[0].status == "uncertain"


@pytest.mark.parametrize(("code", "expected"), [(400, "rejected"), (1200, "uncertain"), (1404, "failed")])
async def test_receipt_keeps_numeric_error_across_process_recovery(logged_in, code, expected):
    peer = _Peer({"result": True}, retcode=code)
    connector = _install(logged_in, peer)
    receipt = await connector.send(OutboundMessage(
        operation_id="op_text", window_ref=f"{CFG.instance_id}:group:{GROUP}", text="正文", is_group=True,
        actions=[EmojiLikeAction(message_ref="802", emoji_id="👍")],
    ))
    assert receipt.state == "delivered" and not receipt.actions
    assert "不可公开" not in str(receipt.detail)
    saved = OneBotEffectAttempt(
        binding="same", state="confirmed", evidence=_encode_receipt(logged_in.settings, receipt),
    )
    recovered = _recover(saved, "same", "recovered", logged_in.settings)
    assert recovered.detail is None and recovered.platform_message_id == "9001"
    assert [like.model_dump() for like in recovered.emoji_likes] == [{"status": expected, "code": code}]
    assert len(peer.sent) == 2


async def test_legacy_delivered_action_has_no_independent_confirmation(logged_in):
    turn, op = new_id("turn"), new_id("op")
    async with session_scope() as session:
        session.add(Operation(
            id=op, actor_id=logged_in.settings.actor_id, kind="delivery", state="succeeded",
            payload={"channel": "onebot", "delivered_actions": [{"emoji_id": "76", "message_ref": "private-ref"}]},
        ))
        session.add(IdempotencyKey(
            id=new_id("idem"), scope="delivery_part", key=f"plan_{turn}:1", result_ref=op,
        ))
    for tid in (turn, new_id("turn")):
        await publish_inbound(
            scope="sample", event_id=tid, channel="onebot", is_group=False, turn_id=tid,
            status="delivered", reason="delivery_confirmed",
        )
    report = await logged_in.client.get("/v1/logs/inbound")
    assert report.status_code == 200 and "private-ref" not in report.text
    rows = report.json()["items"]
    assert len(rows) == 2
    for row in rows:
        assert row["current"]["status"] == "delivered"
        assert row.get("emoji_likes") == ([{"status": "uncertain"}] if row["current"]["turn_id"] == turn else None)
