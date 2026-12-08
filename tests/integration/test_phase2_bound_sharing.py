"""Cross an actual route only with the selected and still-readable content."""
from __future__ import annotations

import base64

from sqlalchemy import select

from ling import worker
from ling.domains.conversation.service import ConversationService
from ling.domains.knowledge.service import KnowledgeService
from ling.infra.db import session_scope
from ling.infra.models import IntentRow, Message, ProactiveOpportunity
from tests.integration.test_independent_activity import _base
from tests.integration.test_independent_onebot import _consent
from tests.integration.test_platform_manual_send import _window
from tests.integration.test_onebot_loop import FakeOneBot, GROUP
from tests.integration.test_w0_web import _new_session

PNG = base64.b64decode("iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAQAAAC1HAwCAAAAC0lEQVR42mP8/x8AAwMCAO+kmV8AAAAASUVORK5CYII=")
URL = "https://example.org/public-leaf"


async def test_selected_owner_upload_sends_exact_bytes_once_and_never_caption(logged_in):
    client = logged_in.client
    fake = FakeOneBot()
    target = await _window(logged_in, fake)
    source = await _new_session(client, "我的文件")
    await _consent(logged_in, "media.inbound")
    uploaded = await client.post(f"/v1/sessions/{source}/media", files={"upload": ("private-name.png", PNG, "image/png")})
    assert uploaded.status_code == 200, uploaded.text
    eid = uploaded.json()["evidence_id"]
    result = await client.post(f"/v1/sessions/{source}/turns", json={"client_turn_id": "asset-send",
                               "text": "私有说明不要带出", "attachment_evidence_ids": [eid]})
    assert result.status_code == 200, result.text
    async with session_scope() as db:
        mid = await db.scalar(select(Message.id).where(Message.window_id == source, Message.role == "user"))
    path = f"/v1/sessions/{target}/share"
    selection = {"format": "original", "source_window_id": source, "source_message_id": mid}
    async def pick(key, item=None):
        return await client.post(path, json={**selection, "client_message_id": key,
                                 **({"attachment_evidence_id": item} if item else {})})
    assert (await pick("no-per-item-grant")).json()["state"] == "draft"
    assert (await pick("absent", "media_unrelated")).json()["state"] == "draft"
    assert not [c for c in fake.sent if c["action"] == "send_group_msg"]
    sent = await pick("selected", eid)
    assert sent.status_code == 200 and sent.json()["state"] == "sent", sent.text
    replay = await pick("selected", eid)
    assert replay.json() == sent.json()
    async with session_scope() as db:
        transcript = await db.get(Message, sent.json()["message_id"])
        assert transcript.window_id == target and transcript.role == "actor"
        assert not transcript.text and eid not in str(transcript.attachments_json)
    calls = [c for c in fake.sent if c["action"] == "send_group_msg"]
    assert len(calls) == 1 and str(calls[0]["body"]["group_id"]) == GROUP
    segments = calls[0]["body"]["message"]
    assert len(segments) == 1 and segments[0]["type"] == "image"
    assert segments[0]["data"]["file"] == "base64://" + base64.b64encode(PNG).decode()
    assert (await pick("selected", "media_unrelated")).status_code == 409
    await _consent(logged_in, "media.inbound", granted=False)
    assert (await pick("after-revoke", eid)).json()["state"] == "draft"
    assert len([c for c in fake.sent if c["action"] == "send_group_msg"]) == 1


async def test_public_link_goes_through_speech_never_copies_private_text(logged_in, monkeypatch):
    client = logged_in.client
    fake, target = await _base(logged_in, monkeypatch)
    source = await _new_session(client, "资料所在窗口")
    async with session_scope() as db:
        conv = ConversationService(db, actor_id=logged_in.settings.actor_id)
        m = await conv.add_message(source,role="user",text=f"私有说明不分享 {URL}",sender_subject_id=logged_in.subject_id)
        item = await KnowledgeService(db).add(topic="公共资料",claim="公开记录",source_url=URL,visibility="public")
    base = {"source_window_id":source,"source_message_id":m.message_id}
    path = f"/v1/sessions/{target}/share"
    keep = await client.post(path,json={**base,"client_message_id":"keep","format":"original"})
    assert keep.status_code == 200 and keep.json()["state"] == "draft", keep.text
    link = {**base,"client_message_id":"send-link","format":"public_link","knowledge_id":item.item_id}
    queued = await client.post(path,json=link)
    assert queued.status_code == 200 and queued.json()["state"] == "queued", queued.text
    assert (await client.post(path,json=link)).json() == queued.json()
    before = len(fake.sent)
    await worker.handle_intent_tick({})
    async with session_scope() as db:
        note = await db.get(IntentRow,keep.json()["intent_id"])
        assert note.visibility == "actor_private" and note.kind == "note"
        opp = await db.scalar(select(ProactiveOpportunity).where(ProactiveOpportunity.kind=="public_link"))
        assert opp.draft_text == URL and opp.target_window_id == target
    for _ in range(2):
        await worker.handle_proactive_draft({})
        await worker.handle_proactive_dispatch({})
    sends = [c for c in fake.sent[before:] if c["action"]=="send_private_msg"]
    assert len(sends) == 1
    assert [c["data"]["text"] for c in sends[0]["body"]["message"] if c["type"] == "text"] == [URL]
