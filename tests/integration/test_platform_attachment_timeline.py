from __future__ import annotations

import pytest
from sqlalchemy import select

from ling.domains.conversation.service import ConversationService
from ling.infra.db import session_scope
from ling.infra.models import Message, MessageAttachment
from tests.integration.test_onebot_loop import (
    CFG, GROUP, FakeOneBot, _bind, _event_body, _install, _post,
)

pytestmark = pytest.mark.w0_web


async def test_onebot_timeline_displays_stored_attachments_not_web_json(logged_in, monkeypatch):
    fake = FakeOneBot()
    _install(logged_in, fake)
    await _bind(logged_in)
    source = "https://gchat.qpic.cn/fixture.gif"
    connector = logged_in.app.state.onebot_connector
    fetched = []

    async def fetch(ref):
        fetched.append(ref)
        return b"GIF89a-test", "application/octet-stream"

    monkeypatch.setattr(connector, "fetch_media", fetch)
    reply = await _post(logged_in, _event_body(
        message_id=987001, message_type="group", sub_type="normal", group_id=int(GROUP),
        message=[
            {"type": "text", "data": {"text": "前"}},
            {"type": "image", "data": {"url": source}},
            {"type": "face", "data": {"id": "14"}},
            {"type": "mface", "data": {"url": source, "summary": "测试表情"}},
            {"type": "text", "data": {"text": "后"}},
        ], raw_message="",
    ))
    assert reply.status_code == 200, reply.text
    mid = reply.json()["message_id"]
    async with session_scope() as db:
        row = await db.get(Message, mid)
        assert row is not None and row.attachments_json is None
        sid = row.window_id
        stored = list(await db.scalars(select(MessageAttachment).where(
            MessageAttachment.message_id == mid,
        ).order_by(MessageAttachment.ordinal)))
        original_states = [item.read_state for item in stored]
        wrong = await ConversationService(db).create_window(subject_id=logged_in.subject_id)
        await db.commit()
    path = f"/v1/sessions/{sid}/messages"
    msgs = await logged_in.client.get(path)
    assert msgs.status_code == 200, msgs.text
    msg = next(item for item in msgs.json()["messages"] if item["message_id"] == mid)
    assert msg["text"] == "前[图片][表情][表情包：测试表情]后"
    assert [att["kind"] for att in msg["attachments"]] == ["image", "face", "sticker"]
    assert msg["attachments"][1]["face_id"] == "14"
    assert msg["attachments"][1]["preview_url"] is None
    preview = msg["attachments"][0]["preview_url"]
    assert preview.endswith(f"/{stored[0].id}/preview") and fetched == []
    response = await logged_in.client.get(preview)
    assert response.status_code == 200, response.text
    assert response.headers["content-type"] == "image/gif"
    assert response.content == b"GIF89a-test" and fetched == [source]
    assert (await logged_in.client.get(preview.replace(sid, wrong.id))).status_code == 404
    async with session_scope() as db:
        states = await db.scalars(select(MessageAttachment.read_state).where(
            MessageAttachment.message_id == mid,
        ).order_by(MessageAttachment.ordinal))
        assert list(states) == original_states
        row = await db.get(Message, mid)
        assert row is not None
        from ling.infra.models import utcnow

        row.retracted_at = utcnow()
        await db.commit()
    assert (await logged_in.client.get(preview)).status_code == 404
    assert fetched == [source]
