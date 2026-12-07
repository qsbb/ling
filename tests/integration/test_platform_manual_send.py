from __future__ import annotations

import httpx
import pytest
from sqlalchemy import func, select

from ling.infra.db import session_scope
from ling.infra.models import Message, Turn, Window
from tests.integration.test_onebot_loop import (
    CFG,
    GROUP,
    FakeOneBot,
    _bind,
    _event_body,
    _install,
    _post,
)

pytestmark = pytest.mark.w0_web


async def _window(env, fake):
    _install(env, fake)
    await _bind(env)
    result = await _post(env, _event_body(
        message_id=93271, message_type="group", sub_type="normal", group_id=int(GROUP),
        message=[{"type": "image", "data": {"file": "fixture.png"}}], raw_message="",
    ))
    assert result.status_code == 200, result.text
    async with session_scope() as db:
        message = await db.get(Message, result.json()["message_id"])
        window = await db.get(Window, message.window_id)
        assert window.trusted_instance_key == ("onebot", "default")
        assert not await db.scalar(select(func.count()).select_from(Turn))
        return window.id


async def test_manual_platform_send_routes_to_group_and_not_a_model_turn(logged_in):
    fake = FakeOneBot()
    sid = await _window(logged_in, fake)
    url = f"/v1/sessions/{sid}"
    body = {"client_message_id": "manual_1", "text": "到群里"}
    rejected = await logged_in.client.post(url + "/turns", json={
        "client_turn_id": "wrong_direction", "text": "不能成为入站",
    })
    assert rejected.status_code == 409
    res = await logged_in.client.post(url + "/send", json=body)
    assert res.status_code == 200 and res.json()["state"] == "sent", res.text
    mid = res.json()["message_id"]
    echo = await _post(logged_in, _event_body(
        message_id=9001, post_type="message_sent", message_type="group",
        group_id=int(GROUP), user_id=int(CFG.self_id), message="到群里",
    ))
    assert echo.status_code == 200
    retry = await logged_in.client.post(url + "/send", json=body)
    assert retry.status_code == 200 and retry.json()["state"] == "sent", retry.text
    sends = [call for call in fake.sent if call["action"].startswith("send_")]
    assert len(sends) == 1
    assert sends[0]["action"] == "send_group_msg" and str(sends[0]["body"]["group_id"]) == GROUP
    async with session_scope() as db:
        row = await db.get(Message, mid)
        assert row is not None and row.text == "到群里" and row.role == "actor" and row.turn_id is None
        assert await db.scalar(select(func.count()).select_from(Message).where(
            Message.window_id == sid, Message.role == "actor",
        )) == 1
        assert not await db.scalar(select(func.count()).select_from(Turn))


@pytest.mark.parametrize("certain", [True, False])
async def test_manual_send_reports_actual_failure_separately_from_unknown(logged_in, certain):
    class DeliveryFake(FakeOneBot):
        async def handler(self, request):
            if not certain and str(request.url).endswith("send_group_msg"):
                self.sent.append({"action": "send_group_msg"})
                raise httpx.ReadTimeout("fixture")
            return await super().handler(request)

    fake = DeliveryFake(fail_after=100)
    sid = await _window(logged_in, fake)
    url = f"/v1/sessions/{sid}/send"
    body = {"client_message_id": "manual_failure", "text": "测试"}
    response = await logged_in.client.post(url, json=body)
    assert response.status_code == 200, response.text
    assert response.json()["state"] == ("failed" if certain else "uncertain"), response.text
    assert response.json()["message_id"] is None
    if not certain:
        again = await logged_in.client.post(url, json=body)
        assert again.json()["state"] == "uncertain"
    assert len([x for x in fake.sent if x["action"] == "send_group_msg"]) == 1
