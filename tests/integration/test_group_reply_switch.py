"""真实签名消息、设置发布和测试 PostgreSQL。OneBot 出口由本地假服务记录。"""

from __future__ import annotations

import pytest
from sqlalchemy import select

from ling.capabilities.delivery import DeliveryService
from ling.contracts.v1 import EmojiLikeAction, OperationState, PokeAction
from ling.domains.goals.delivery_reconcile import reconcile_deliveries
from ling.infra.db import session_scope
from ling.infra.models import Message, Operation, OutboxEvent
from ling.ports.channel import OutboundMessage
from tests.integration.conftest import TestEnv, publish_group_reply_delivery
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

pytestmark = pytest.mark.w0_web


def _group(mid: int, text: str) -> bytes:
    return _event_body(
        message_type="group", sub_type="normal", group_id=int(GROUP), message_id=mid,
        message=text, raw_message=text,
    )


async def test_group_mute_keeps_input_and_decision_but_does_not_generate_or_replay(
    logged_in: TestEnv, monkeypatch: pytest.MonkeyPatch,
) -> None:
    peer = FakeOneBot()
    _install(logged_in, peer)
    await _bind(logged_in)
    router = _LongReplyRouter(logged_in.app.state.router, long_text="在呀。")
    monkeypatch.setattr(logged_in.app.state, "router", router)
    await publish_group_reply_delivery(logged_in, enabled=False)
    mention = _group(401, "[CQ:at,qq=10001] 在吗")
    muted = (await _post(logged_in, mention)).json()
    assert muted["accepted"] and muted["decision"] == "reply"
    assert not muted["delivered"] and not peer.sent and router.generation_calls == 0
    trace = (await logged_in.client.get("/v1/logs/inbound")).json()["items"][0]["current"]
    assert (trace["status"], trace["reason"]) == ("rule_skip", "group_reply_delivery_disabled")
    assert trace["settings"] == [
        {"key": "dialogue.group_reply_delivery_enabled", "source": "global", "value": False}
    ]
    async with session_scope() as session:
        rows = (await session.scalars(select(Message))).all()
        assert [(m.role, m.attention_state, m.handled_as) for m in rows] == [("user", "seen", "ignored")]
    await publish_group_reply_delivery(logged_in, enabled=True)
    assert (await _post(logged_in, mention)).json()["duplicate"]
    assert (await _post(logged_in, _group(402, "[CQ:at,qq=10001] 你好"))).json()["delivered"]
    assert [call["action"] for call in peer.sent] == ["send_group_msg"]
    await publish_group_reply_delivery(logged_in, enabled=False)
    quoted = (await _post(logged_in, _group(403, "[CQ:reply,id=9001] 那刚才呢"))).json()
    assert quoted["decision"] == "reply" and not quoted["delivered"] and router.generation_calls == 1
    assert (await _post(logged_in, _event_body(message_id=404, message="私聊在吗"))).json()["delivered"]
    assert [call["action"] for call in peer.sent] == ["send_group_msg", "send_private_msg"]


@pytest.mark.usefixtures("enabled_group_replies")
@pytest.mark.parametrize("after_parts", [0, 1])
async def test_publish_mute_between_decision_and_sends(
    logged_in: TestEnv, monkeypatch: pytest.MonkeyPatch, after_parts: int,
) -> None:
    from ling.kernel.bridge import WindowSendGate

    peer = FakeOneBot()
    _install(logged_in, peer)
    await _bind(logged_in)
    router = _LongReplyRouter(logged_in.app.state.router, long_text="我听到了。\n\n等我一下。")
    monkeypatch.setattr(logged_in.app.state, "router", router)

    async def pace(self, *, first: bool, typing_seconds: float = 0) -> float:
        if len(peer.sent) == after_parts:
            await publish_group_reply_delivery(logged_in, enabled=False)
        return 0

    monkeypatch.setattr(WindowSendGate, "pace", pace)
    event = _group(405, "[CQ:at,qq=10001] 说说看")
    result = (await _post(logged_in, event)).json()
    assert router.generation_calls == 1 and result["parts_total"] == 2
    assert not result["delivered"] and result["parts_sent"] == after_parts
    assert len(peer.sent) == after_parts
    assert "群聊回复投递已关闭" in result["reason"]
    async with session_scope() as session:
        actor = await session.scalar(select(Message).where(Message.role == "actor"))
        if after_parts:
            assert actor is not None and actor.text == "我听到了。" and actor.delivery_confirmed_at
        else:
            assert actor is None or (not actor.text and not actor.delivery_confirmed_at and actor.state == "stopped")
        extract = await session.scalar(select(OutboxEvent).where(OutboxEvent.topic == "memory.extract"))
        assert extract is not None and "等我一下" not in str(extract.payload)
    await publish_group_reply_delivery(logged_in, enabled=True)
    assert (await _post(logged_in, event)).json()["duplicate"]
    assert len(peer.sent) == after_parts


@pytest.mark.parametrize("reaction", ["like", "poke"])
async def test_group_reaction_requires_current_permission(logged_in: TestEnv, reaction: str) -> None:
    peer = FakeOneBot()
    connector = _install(logged_in, peer)
    message = OutboundMessage(
        operation_id="op_group_action", window_ref=f"{CFG.instance_id}:group:{GROUP}",
        text="", is_group=True, actions=[
            EmojiLikeAction(message_ref="991", emoji_id="👍") if reaction == "like"
            else PokeAction(target_user_ref=QQ_USER, group_id=GROUP)
        ],
    )
    for enabled in (False, True):
        await publish_group_reply_delivery(logged_in, enabled=enabled)
        async with session_scope() as session:
            result = await DeliveryService(session).deliver(
                connector=connector, message=message, actor_id=logged_in.settings.actor_id,
                subject_id=logged_in.subject_id,
            )
        assert result.delivered is enabled
        if not enabled:
            assert result.state is OperationState.cancelled and not peer.sent
    assert [call["action"] for call in peer.sent] == [
        "set_msg_emoji_like" if reaction == "like" else "send_poke"
    ]


@pytest.mark.usefixtures("enabled_group_replies")
async def test_group_mute_cancels_pending_even_before_text_is_ready(logged_in: TestEnv) -> None:
    peer = FakeOneBot()
    connector = _install(logged_in, peer)
    async with session_scope() as session:
        pending = await DeliveryService(session).record_pending(
            connector_id="onebot", actor_id=logged_in.settings.actor_id,
            subject_id=logged_in.subject_id, window_ref=f"{CFG.instance_id}:group:{GROUP}",
            is_group=True, plan_id="plan_pending_mute", turn_id="turn_pending_mute",
            reason="generation_timeout", detail="待续发的群回复",
        )
        pending_id = pending.id
    await publish_group_reply_delivery(logged_in, enabled=False)
    await reconcile_deliveries(connector_for=lambda _channel: connector)
    async with session_scope() as session:
        row = await session.get(Operation, pending_id)
        assert row is not None and row.state == OperationState.cancelled.value
    await publish_group_reply_delivery(logged_in, enabled=True)
    report = await reconcile_deliveries(connector_for=lambda _channel: connector)
    assert report.pending_scanned == 0 and not peer.sent


@pytest.mark.parametrize("revoke", [True, False])
async def test_permission_for_group_mention_is_checked_after_pacing(logged_in, monkeypatch, revoke):
    from ling.kernel.bridge import WindowSendGate
    from tests.integration.test_settings_connector_config import _put

    fake = FakeOneBot()
    _install(logged_in, fake)
    response = await _put(logged_in, "access", {"set": {
        "LING_ACCESS_MODE": "whitelist", "LING_ACCESS_LIST": [QQ_USER], "LING_ACCESS_GROUPS": [GROUP],
    }})
    assert response.status_code == 202
    router = _LongReplyRouter(logged_in.app.state.router, long_text="听到了。")
    monkeypatch.setattr(logged_in.app.state, "router", router)
    paced = []

    async def pace(self, *, first, typing_seconds=0):
        if revoke and not paced:
            changed = await _put(logged_in, "access", {"set": {"LING_ACCESS_GROUPS": ["100200300"]}},
                                 headers={"If-Match": "1"})
            assert changed.status_code == 202 and changed.json()["state"] == "active"
        paced.append(True)
        return 0

    monkeypatch.setattr(WindowSendGate, "pace", pace)
    text = "[CQ:at,qq=10001] 你好"
    await _post(logged_in, _event_body(message_type="group", group_id=int(GROUP), user_id=100200301,
                                      message_id=801, message=text, raw_message=text))
    assert paced and router.generation_calls == 1
    assert bool(fake.sent) is not revoke
