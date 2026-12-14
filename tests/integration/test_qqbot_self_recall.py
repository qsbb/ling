"""QQ 官方私聊：从真实签名 Webhook 和模型候选一路检查到模拟平台 DELETE。"""

from dataclasses import replace

import httpx
import pytest
from sqlalchemy import select

from ling.infra.db import session_scope
from ling.infra.models import Message
from tests.integration.test_qqbot_loop import (
    CFG,
    OPENID,
    FakeQQBot,
    _bind,
    _c2c_event,
    _install,
    _post,
)
from tests.integration.test_self_recall import QUESTION, RECALL
from tests.integration.test_self_recall import dialogue as dialogue

pytestmark = pytest.mark.w0_web


@pytest.mark.parametrize("case", ["private", "group_only", "expired", "timeout", "swapped"])
async def test_official_private_recall_rechecks_own_receipt(logged_in, dialogue, case):
    deletes = []
    now = 0.0

    class Peer(FakeQQBot):
        async def handler(self, request):
            if request.method == "DELETE":
                deletes.append(request.url.path)
                if case == "timeout":
                    raise httpx.ReadTimeout("平台未确认", request=request)
                return httpx.Response(200)
            return await super().handler(request)

    cfg = replace(
        CFG, own_group_recall=case == "group_only", supports_group=case == "group_only",
        official_scopes=frozenset({"group_admin"}) if case == "group_only" else frozenset(),
    )
    connector, peer = _install(logged_in, cfg=cfg, fake=Peer(), clock=lambda: now)
    logged_in.app.state.connector_runtime._publish("qqbot", "default", {"qqbot_connector": connector})
    await _bind(logged_in)
    dialogue.replies.extend(["金黄色。", "我再确认一下。"])
    first = await _post(logged_in, _c2c_event(QUESTION, msg_id="private-first"))
    assert first.json()["delivered"], first.text
    assert len(peer.sends) == 1
    ref = f"{cfg.instance_id}:private:{OPENID}"
    if case == "expired":
        now += 120
    eligible = case not in {"expired", "group_only"}
    assert connector.can_recall_send(ref, "qqmsg-1", is_group=False) is eligible
    assert not connector.can_recall_group_send(ref, "qqmsg-1")
    assert not connector.can_recall_send(ref + "2", "qqmsg-1", is_group=False)
    assert not connector.can_recall_send(ref, "private-first", is_group=False)
    if case == "swapped":
        async def deactivate():
            connector._ling_runtime_active = False

        dialogue.before_decision_end = deactivate
    dialogue.decisions.append((RECALL, "stop"))
    body = _c2c_event("你确定吗？", msg_id="private-check")
    second = await _post(logged_in, body)
    assert second.status_code == 200, second.text
    if eligible:
        assert dialogue.behavior_inputs[0]["candidates"] == {"r1": "金黄色。"}
    else:
        assert dialogue.calls == ["language", "language"]
    await _post(logged_in, body)
    async with session_scope() as session:
        message = (await session.scalars(select(Message).where(
            Message.role == "actor", Message.text == "金黄色。",
        ))).one()
        if case in {"private", "timeout"}:
            assert deletes == [f"/v2/users/{OPENID}/messages/qqmsg-1"]
            assert message.recall_state == ("recalled" if case == "private" else "uncertain")
            assert (message.recalled_at is not None) is (case == "private")
            assert not connector.can_recall_send(ref, "qqmsg-1", is_group=False)
        else:
            assert deletes == []
            assert message.recalled_at is None
