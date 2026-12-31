"""私聊里没绑定过的号：自动注册成独立自然人，但**不**合并到任何人。

边界是刻意的：

- 注册只是给消息一个主体可挂（否则消息进不了流水线）；
- 合并会共享主人的全部记忆，必须由管理员看过是谁之后手动做
  （`/settings/identity` 的合并/拆开）。

这里走的是**真实入站链路**（`/v1/onebot/events`），所以开关没接上线、
或者注册之后偷偷并到了主人身上，测试都会红。
"""

from __future__ import annotations

import dataclasses
from datetime import timedelta

import pytest
from sqlalchemy import select

from ling.domains.identity.service import IdentityService
from ling.infra.db import session_scope
from ling.infra.models import ActorAccount, Message, Window, utcnow
from ling.kernel.attention_tickets_runtime import process_due_tickets
from tests.integration.conftest import TestEnv, logged_in  # noqa: F401 - fixture
from tests.integration.test_onebot_loop import (  # noqa: PLC2701 - 复用同一套假 OneBot
    FakeOneBot,
    _event_body,
    _install,
    _post,
    _simulate_send_intervals,
)

pytestmark = pytest.mark.w0_web

INSTANCE = "onebot-loop"
UNKNOWN_QQ = 100200300


async def test_unbound_private_is_rejected_when_flag_is_off(logged_in: TestEnv) -> None:  # noqa: F811
    fake = FakeOneBot()
    _install(logged_in, fake)
    logged_in.app.state.settings = dataclasses.replace(logged_in.app.state.settings, auto_register_private=False)

    response = await _post(logged_in, _event_body(user_id=UNKNOWN_QQ))
    assert response.status_code == 200, response.text
    body = response.json()
    assert body["accepted"] is False, body
    assert "绑定" in body["reason"], body


async def test_unbound_private_defaults_to_independent_contact(logged_in: TestEnv, monkeypatch) -> None:  # noqa: F811
    _simulate_send_intervals(monkeypatch)
    fake = FakeOneBot()
    _install(logged_in, fake)

    response = await _post(logged_in, _event_body(user_id=UNKNOWN_QQ))
    assert response.status_code == 200, response.text
    body = response.json()
    assert body["accepted"] and body["delivered"], body
    assert any(send["action"] == "send_private_msg" and int(send["body"]["user_id"]) == UNKNOWN_QQ for send in fake.sent)

    # 注册出来了，但**不是**主人：没合并就拿不到主人的记忆。
    async with session_scope() as session:
        row = (
            await session.execute(
                select(ActorAccount).where(
                    ActorAccount.connector_instance == INSTANCE,
                    ActorAccount.external_account_id == str(UNKNOWN_QQ),
                )
            )
        ).scalar_one()
        owner = await IdentityService(session).owner_subject_id()

    assert row.proof == "pending", "自动注册不是身份证明，不能是 proven"
    assert row.subject_id != owner, "未经管理员合并，不能等于主人"


async def test_group_contact_can_receive_merged_private_reply(logged_in: TestEnv, monkeypatch) -> None:  # noqa: F811
    _simulate_send_intervals(monkeypatch)
    fake = FakeOneBot()
    _install(logged_in, fake)
    logged_in.app.state.attention_tickets_active = True
    group = await _post(logged_in, _event_body(
        message_type="group", group_id=7001, sub_type="normal", message_id=222, user_id=UNKNOWN_QQ,
    ))
    assert group.json()["accepted"]
    for mid in (223, 224):
        result = (await _post(logged_in, _event_body(user_id=UNKNOWN_QQ, message_id=mid))).json()
        assert result["accepted"] and result["decision"] == "deferred_attention", result
    assert not fake.sent
    assert await process_due_tickets(logged_in.app, now=utcnow() + timedelta(seconds=5)) == ["done"]
    sends = [send for send in fake.sent if send["action"] == "send_private_msg"]
    assert sends and all(int(send["body"]["user_id"]) == UNKNOWN_QQ for send in sends)
    async with session_scope() as db:
        contact = (await db.scalars(select(ActorAccount).where(
            ActorAccount.external_account_id == str(UNKNOWN_QQ),
        ))).one()
        assert contact.proof == "pending" and contact.subject_id != logged_in.subject_id
        window = (await db.scalars(select(Window).where(Window.subject_id == contact.subject_id))).one()
        assert window.visibility == "subject_private"
        assert list(await db.scalars(select(Message.handled_as).where(
            Message.window_id == window.id, Message.role == "user",
        ))) == ["replied", "replied"]
        (turn_id,) = (await db.scalars(select(Message.turn_id).where(
            Message.window_id == window.id, Message.role == "actor",
        ).distinct())).all()
        assert turn_id
        assert not await IdentityService(db).owns_private_window(window, logged_in.subject_id)
