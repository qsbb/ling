"""Cross an actual route only with the selected and still-readable content."""
from __future__ import annotations

import base64

from sqlalchemy import select

from ling import worker
from ling.domains.conversation.service import ConversationService
from ling.domains.knowledge.service import KnowledgeService
from ling.infra.db import session_scope
from ling.infra.models import IdempotencyKey, IntentRow, Message, ProactiveOpportunity
from tests.integration.test_independent_activity import _base
from tests.integration.test_independent_onebot import _consent
from tests.integration.test_onebot_loop import GROUP, FakeOneBot
from tests.integration.test_platform_manual_send import _window
from tests.integration.test_w0_web import _new_session

PNG = base64.b64decode("iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAQAAAC1HAwCAAAAC0lEQVR42mP8/x8AAwMCAO+kmV8AAAAASUVORK5CYII=")
URL = "https://example.org/public-leaf"


async def test_selected_owner_upload_sends_exact_bytes_once_and_never_caption(logged_in):
    client = logged_in.client
    class SeenAtReceiver(FakeOneBot):
        async def handler(self, request):
            if request.url.path == "/send_group_msg":
                # An independent connection can see an unknown claim before the
                # receiving adapter touches the bytes, even if the caller crashes.
                async with session_scope() as check:
                    assert await check.scalar(select(IdempotencyKey.id).where(
                        IdempotencyKey.scope == "owner_im_share", IdempotencyKey.result_ref.endswith("|uncertain|")))
            return await super().handler(request)
    fake = SeenAtReceiver()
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
        await KnowledgeService(db).add(topic="公共资料",claim="公开记录",source_url=URL,visibility="public")
    base = {"source_window_id":source,"source_message_id":m.message_id}
    path = f"/v1/sessions/{target}/share"
    keep = await client.post(path,json={**base,"client_message_id":"keep","format":"original"})
    assert keep.status_code == 200 and keep.json()["state"] == "draft", keep.text
    link = {**base,"client_message_id":"send-link","format":"public_link","public_url":URL}
    queued = await client.post(path,json=link)
    assert queued.status_code == 200 and queued.json()["state"] == "queued", queued.text
    assert (await client.post(path,json=link)).json() == queued.json()
    missing = {**link, "client_message_id":"unseen-url","public_url":"https://example.org/other"}
    assert (await client.post(path,json=missing)).json()["state"] == "draft"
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


async def test_official_qq_uses_destination_passive_token_not_source_or_upload_id(logged_in):
    import json

    import httpx

    from ling.infra.models import Window
    from tests.integration.test_qqbot_loop import (
        APP_ID,
        OPENID,
        FakeClock,
        FakeQQBot,
        _bind,
        _c2c_event,
        _install,
        _post,
    )

    class Official(FakeQQBot):
        async def handler(self, request):
            if request.url.path.endswith("/files"):
                self.sends.append({"path":request.url.path,"body":json.loads(request.content)})
                return httpx.Response(200,json={"file_info":"target-upload-only"})
            return await super().handler(request)

    clock=FakeClock()
    _, fake=_install(logged_in,fake=Official(),clock=clock)
    await _bind(logged_in)
    inbound = await _post(logged_in,_c2c_event("这边可收图",msg_id="official-destination-token"))
    assert inbound.status_code == 200, inbound.text
    async with session_scope() as db:
        win=await db.scalar(select(Window).where(Window.channel=="qqbot"))
        assert win.platform_account_ref==APP_ID and win.platform_reference.endswith(OPENID)
        target=win.id
    client=logged_in.client
    source=await _new_session(client)
    await _consent(logged_in,"media.inbound")
    upload=await client.post(f"/v1/sessions/{source}/media",files={"upload":("a.png",PNG,"image/png")})
    eid=upload.json()["evidence_id"]
    response=await client.post(f"/v1/sessions/{source}/turns",json={
        "client_turn_id":"web-source-id","text":f"私人注释 {URL}","attachment_evidence_ids":[eid]})
    assert response.status_code==200, response.text
    async with session_scope() as db:
        m=await db.scalar(select(Message).where(Message.window_id==source,Message.role=="user"))
        await KnowledgeService(db).add(topic="公共资料",claim="已核对链接",source_url=URL,visibility="public")
        mid=m.id
    share=f"/v1/sessions/{target}/share"
    base={"source_window_id":source,"source_message_id":mid}
    before=len(fake.sends)
    for choice in ({"format":"public_link","public_url":URL}, {"format":"original","attachment_evidence_id":eid}):
        body={"client_message_id":choice["format"],**base,**choice}
        delivery=await client.post(share,json=body)
        assert delivery.status_code==200 and delivery.json()["state"]=="sent", delivery.text
        assert (await client.post(share,json=body)).json()==delivery.json()
    transmitted=fake.sends[before:]
    assert len(transmitted)==3, transmitted
    link, staged, sent=transmitted
    assert link["body"]["content"]==URL
    assert sent["path"]==link["path"]==f"/v2/users/{OPENID}/messages"
    assert link["body"]["msg_id"]==sent["body"]["msg_id"]=="official-destination-token"
    assert staged["path"]==f"/v2/users/{OPENID}/files"
    assert staged["body"]["file_data"]==base64.b64encode(PNG).decode() and not staged["body"]["srv_send_msg"]
    assert sent["body"]["media"]=={"file_info":"target-upload-only"}
    assert "私人注释" not in str(transmitted) and "web-source-id" not in str(transmitted)
    clock.value += 86400
    expired=await client.post(share,json={"client_message_id":"expired",**base,"format":"original",
                                        "attachment_evidence_id":eid})
    assert expired.status_code==200 and expired.json()["state"]=="draft", expired.text
    assert len(fake.sends)==before+3
