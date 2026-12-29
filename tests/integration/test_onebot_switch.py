"""Changing the receiver must not split a conversation or redirect a reply."""

from __future__ import annotations

import json
from dataclasses import replace

import httpx
import pytest
from connectors.onebot.connector import OneBotV11Connector
from sqlalchemy import select

from ling.capabilities.onebot_ipc_wire import Rejected
from ling.domains.conversation.service import ConversationService
from ling.infra.db import session_scope
from ling.infra.models import Message, Window
from ling.kernel.bridge import InboundBridge
from ling.kernel.onebot_ipc_actions import _window
from tests.integration.test_onebot_loop import (
    CFG,
    GROUP,
    QQ_USER,
    FakeOneBot,
    _bind,
    _event_body,
    _install,
    _post,
)

pytestmark = pytest.mark.w0_web


def _poke(*, group: bool = False, bystander: bool = False) -> dict:
    return {
        "post_type": "notice", "notice_type": "notify", "sub_type": "poke",
        "user_id": int(QQ_USER), "self_id": int(CFG.self_id), "time": 1750000000,
        "target_id": 30003 if bystander else int(CFG.self_id),
        **({"group_id": int(GROUP)} if group else {}),
    }


async def test_private_poke_stays_in_authenticated_window(logged_in):
    env = logged_in
    _install(env, FakeOneBot())
    await _bind(env)
    first = (await _post(env, _event_body(message_id=111))).json()
    assert first["accepted"] and first["delivered"]
    second = (await _post(env, json.dumps(_poke()).encode())).json()
    assert second["accepted"]
    async with session_scope() as db:
        window = (await db.scalars(select(Window).where(
            Window.channel == "onebot", Window.visibility == "subject_private",
        ))).one()
        assert window.platform_account_ref == CFG.self_id
        assert (await db.scalars(select(Message.window_id).where(Message.role == "user"))).all() == [
            window.id, window.id,
        ]


async def test_wrong_receiver_cannot_create_a_window(logged_in):
    fake = FakeOneBot()
    _install(logged_in, fake)
    await _bind(logged_in)
    for body in [_event_body(self_id=99999), json.dumps(_poke() | {"self_id": 99999}).encode()]:
        result = (await _post(logged_in, body)).json()
        assert not result["accepted"] and "接收账号" in result["reason"]
    async with session_scope() as db:
        assert not await db.scalar(select(Window.id).where(Window.channel == "onebot"))
    assert not fake.sent


@pytest.mark.parametrize("transport", ["http", "forward_ws", "reverse_ws"])
@pytest.mark.parametrize("bystander", [False, True])
async def test_group_pokes_have_the_message_receiver(logged_in, transport, bystander):
    cfg = replace(CFG, poke_bystander_enabled=True, transport=transport)
    async with httpx.AsyncClient(transport=httpx.MockTransport(FakeOneBot().handler)) as client:
        connector = OneBotV11Connector(cfg, http=client)
        msg = connector.normalize_inbound(json.loads(_event_body(message_type="group", group_id=int(GROUP))))
        poke = connector.normalize_inbound(_poke(group=True, bystander=bystander))
        assert poke.receiver_account_ref == msg.receiver_account_ref == CFG.self_id
        assert poke.account_ref == QQ_USER and poke.mentions_actor is not bystander
        async with session_scope() as db:
            bridge = InboundBridge(
                db, coordinator=None, connector=connector, secret_box=logged_in.app.state.secret_box,
                trusted_instance_key=("onebot", "default"), persona_id=logged_in.settings.persona_id,
                actor_id=logged_in.settings.actor_id,
            )
            first, _ = await bridge._ensure_window(subject_id=logged_in.subject_id, envelope=msg, is_group=True)
            second, created = await bridge._ensure_window(subject_id=logged_in.subject_id, envelope=poke, is_group=True)
            assert second.id == first.id and not created


async def test_background_reply_targets_original_window_despite_legacy_poke(logged_in):
    env = logged_in
    connector = _install(env, FakeOneBot())
    normal = connector.normalize_inbound(json.loads(_event_body(message_type="group", group_id=int(GROUP))))
    legacy = connector.normalize_inbound(_poke(group=True)).model_copy(update={"receiver_account_ref": None})
    route = {"instance": "default", "namespace": CFG.instance_id, "account": CFG.self_id}
    async with session_scope() as db:
        bridge = InboundBridge(
            db, coordinator=None, connector=connector, secret_box=env.app.state.secret_box,
            trusted_instance_key=("onebot", "default"), persona_id=env.settings.persona_id, actor_id=env.settings.actor_id,
        )
        first, _ = await bridge._ensure_window(subject_id=env.subject_id, envelope=normal, is_group=True)
        extra, _ = await bridge._ensure_window(subject_id=env.subject_id, envelope=legacy, is_group=True)
        assert extra.id != first.id
        service = ConversationService(db, actor_id=env.settings.actor_id)
        msg = await service.add_message(first.id, role="user", text="原消息", sender_subject_id=env.subject_id)
        poke = await service.add_message(extra.id, role="user", text="旧窗", sender_subject_id=env.subject_id)
        await db.flush()

        async def locate(mid, **changes):
            return await _window(db, env.settings, route | changes, normal.window_ref, True, env.subject_id, group_source=mid)

        assert (await locate(msg.message_id)).id == first.id
        with pytest.raises(Rejected):
            await locate(poke.message_id)
        with pytest.raises(Rejected):
            await locate("missing")
        with pytest.raises(Rejected):
            await locate(msg.message_id, account="55555")
        with pytest.raises(Rejected):
            await locate(msg.message_id, instance="other")
