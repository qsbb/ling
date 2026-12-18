"""Normal OneBot ingress preserves only structured mention provenance."""

import pytest
from connectors.onebot.connector import OneBotV11Connector
from sqlalchemy import select

from ling.infra.db import session_scope
from ling.infra.models import IdempotencyKey, Message
from ling.infra.platform_messages import ONEBOT_VIEW_SOURCE_SCOPE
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


def at(qq):
    return {"type": "at", "data": {"qq": qq}}


def text(content):
    return {"type": "text", "data": {"text": content}}


@pytest.mark.parametrize(("body", "raw", "refs", "addressed"), [
    ([at("20002"), at(10001), at("all"), at("20002"), text("讨论")], "", ["20002", "10001", "all"], True),
    ("[CQ:at,qq=10001][CQ:at,qq=30003][CQ:at,qq=all]讨论", "", ["10001", "30003", "all"], True),
    ([text("[CQ:at,qq=10001] @30003")], "[CQ:at,qq=10001]", [], False),
    ("&#91;CQ:at,qq=10001&#93; @所有人", "", [], False),
    ("渲染文字", "[CQ:at,qq=all]", ["all"], False),
    ([at("无效名"), at(True), at("１２３"), at("9" * 33), *[at(n) for n in range(200, 260)]],
     "", [str(n) for n in range(200, 232)], False),
])
async def test_native_refs_survive_normal_group_webhook(logged_in, body, raw, refs, addressed):
    _install(logged_in, FakeOneBot())
    await _bind(logged_in)
    envelope = OneBotV11Connector(CFG).normalize_inbound({
        "post_type": "message", "message_type": "group", "group_id": int(GROUP),
        "message_id": 999123, "self_id": 10001, "user_id": 20002,
        "message": body, "raw_message": raw,
    })
    assert envelope.platform_mention_refs == refs
    assert envelope.mentions_actor is addressed
    result = await _post(logged_in, _event_body(
        message_type="group", sub_type="normal", group_id=int(GROUP),
        message_id=999123, message=body, raw_message=raw,
    ))
    assert result.status_code == 200 and result.json()["accepted"], result.text
    async with session_scope() as db:
        message, = list(await db.scalars(select(Message).join(
            IdempotencyKey, IdempotencyKey.key == Message.id,
        ).where(
            IdempotencyKey.scope == ONEBOT_VIEW_SOURCE_SCOPE,
            IdempotencyKey.result_ref.startswith("10001:999123:"),
        )))
        assert message.platform_mentions == refs


async def test_private_and_legacy_messages_have_no_group_mention_evidence(logged_in):
    _install(logged_in, FakeOneBot())
    await _bind(logged_in)
    result = await _post(logged_in, _event_body(
        message_id=999124, message=[at("10001"), text("私聊")],
    ))
    assert result.status_code == 200 and result.json()["accepted"], result.text
    async with session_scope() as db:
        received = await db.scalar(select(Message).where(Message.role == "user"))
        assert received is not None and received.platform_mentions is None
        legacy = Message(id="pre-native-ref", window_id=received.window_id, role="user", text="@10001")
        db.add(legacy)
        await db.flush()
        assert await db.scalar(select(Message.platform_mentions.is_(None)).where(Message.id == legacy.id))
