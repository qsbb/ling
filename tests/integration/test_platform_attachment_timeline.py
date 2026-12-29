from __future__ import annotations

import httpx
import pytest
from sqlalchemy import select

from ling.domains.conversation.service import ConversationService
from ling.infra.db import session_scope
from ling.infra.models import Message, MessageAttachment
from tests.integration.test_onebot_loop import (
    GROUP,
    FakeOneBot,
    _bind,
    _event_body,
    _install,
    _post,
)

pytestmark = pytest.mark.w0_web


class PreviewBot(FakeOneBot):
    login = 10001

    async def handler(self, request):
        if request.url.path.endswith("/get_login_info"):
            return httpx.Response(200, json={"status": "ok", "retcode": 0, "data": {"user_id": self.login}})
        return await super().handler(request)


async def test_onebot_timeline_displays_stored_attachments_not_web_json(logged_in, monkeypatch):
    fake = PreviewBot()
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


async def test_outbound_sticker_needs_confirmed_receipt_and_never_duplicates(logged_in):
    from ling.capabilities.sticker_timeline import record_confirmed_sticker
    from ling.infra.models import DeliveryReceiptRow

    env = logged_in
    async with session_scope() as db:
        conversation = ConversationService(db, actor_id=env.settings.actor_id)
        window = await conversation.create_window(subject_id=env.subject_id, channel="onebot")
        args = dict(data_dir=env.settings.data_dir, actor_id=env.settings.actor_id,
                    window_id=window.id, turn_id="turn_fixture", sticker_id="sticker_missing")
        outcome = DeliveryReceiptRow(
            id="rcpt_fixture", operation_id="op_fixture", channel="onebot",
            state="uncertain", platform_message_id="123",
        )
        assert await record_confirmed_sticker(db, receipt=outcome, **args) is None
        assert not await db.scalar(select(Message.id).where(Message.window_id == window.id))
        outcome.state = "sent"
        mid = await record_confirmed_sticker(db, receipt=outcome, **args)
        assert mid and (await record_confirmed_sticker(db, receipt=outcome, **args)) == mid
        await db.commit()
        sid = window.id
    result = await env.client.get(f"/v1/sessions/{sid}/messages")
    assert result.status_code == 200, result.text
    (message,) = result.json()["messages"]
    (item,) = message["attachments"]
    assert message["role"] == "actor" and message["message_id"] == mid
    assert item["kind"] == "sticker" and item["sticker_id"] == "sticker_missing"


async def _photo(env):
    bot = PreviewBot()
    connector = _install(env, bot)
    await _bind(env)
    posted = await _post(env, _event_body(
        message_id=3366901, message_type="group", sub_type="normal", group_id=int(GROUP),
        message=[{"type": "image", "data": {"url": "https://gchat.qpic.cn/example.gif"}}], raw_message="",
    ))
    mid = posted.json()["message_id"]
    async with session_scope() as db:
        row = await db.scalar(select(MessageAttachment).where(MessageAttachment.message_id == mid))
        sid, aid = row.window_id, row.id
    timeline = f"/v1/sessions/{sid}/messages"

    async def attachment():
        messages = (await env.client.get(timeline)).json()["messages"]
        message = next(it for it in messages if it["message_id"] == mid)
        return message["attachments"][0]

    return bot, connector, aid, mid, sid, attachment


async def test_preview_requires_original_login_and_rechecks_original(logged_in, monkeypatch):
    from ling.infra.models import utcnow

    bot, connector, aid, mid, sid, attachment = await _photo(logged_in)
    item = await attachment()
    url = item["preview_url"]
    calls = []

    async def fetch(ref):
        calls.append(ref)
        async with session_scope() as db:
            (await db.get(Message, mid)).recalled_at = utcnow()
            await db.commit()
        return b"GIF89a-late", "image/gif"

    monkeypatch.setattr(connector, "fetch_media", fetch)
    bot.login = 10002
    wrong = await logged_in.client.get(url)
    assert wrong.status_code == 404 and not calls
    assert wrong.headers["X-Ling-Preview"] == "unverified"
    assert "X-Ling-Preview" not in (await logged_in.client.get(url.replace(sid, "other"))).headers
    assert item["attachment_id"] == aid and item["preview_version"]
    bot.login = 10001
    late = await logged_in.client.get(url)
    assert late.status_code == 404 and "X-Ling-Preview" not in late.headers and len(calls) == 1
    assert (await logged_in.client.get(url)).status_code == 404 and len(calls) == 1


async def test_preview_local_copy_works_offline_and_expires_with_evidence(logged_in, monkeypatch):
    from ling.infra.models import MediaEvidenceRow, utcnow

    bot, connector, aid, mid, sid, attachment = await _photo(logged_in)
    original = await attachment()
    url = original["preview_url"]
    local = logged_in.settings.data_dir / "media" / "fixture.gif"
    local.parent.mkdir(parents=True, exist_ok=True)
    local.write_bytes(b"GIF89a-local")

    async def unexpected(*args, **kwargs):
        pytest.fail("preview must not use the network")

    monkeypatch.setattr(connector, "fetch_media", unexpected)
    monkeypatch.setattr(connector, "verified_recovery_receiver", unexpected)
    async with session_scope() as db:
        row = await db.get(MessageAttachment, aid)
        db.add(MediaEvidenceRow(
            id="med_photo", window_id=sid, actor_id=row.actor_id, subject_id=logged_in.subject_id,
            source_event_id=f"message:{mid}", dedupe_key="original", kind="image", media_ref=f"file:{local}",
        ))
        await db.flush()
        row.evidence_id = "med_photo"
        await db.commit()
    assert (await logged_in.client.get(url)).content == local.read_bytes()
    assert (await attachment())["preview_version"] != original["preview_version"]
    async with session_scope() as db:
        (await db.get(MediaEvidenceRow, "med_photo")).expires_at = utcnow()
        await db.commit()
    expired = await logged_in.client.get(url)
    assert expired.status_code == 404 and expired.headers["X-Ling-Preview"] == "expired"
    item = await attachment()
    assert item["preview_url"] is None and item["preview_status"] == "expired"


async def test_preview_diagnostics_restrict_retry_and_do_not_expose_locator(logged_in, monkeypatch):
    from ling.ports.channel import ChannelErrorKind, MediaFetchError

    bot, connector, aid, mid, sid, attachment = await _photo(logged_in)
    url = (await attachment())["preview_url"]
    for status, reason in [(403, "denied"), (404, "missing"), (410, "expired"), (503, "network"), (200, "format")]:
        async def fetch(ref, status=status):
            if status == 200:
                return b"not a bitmap", "image/png"
            raise MediaFetchError(ChannelErrorKind.rejected, ref, code="media_http_error", called=True,
                                  http_status=status, retriable=status >= 500)
        monkeypatch.setattr(connector, "fetch_media", fetch)
        result = await logged_in.client.get(url)
        assert result.status_code == 404 and result.headers["X-Ling-Preview"] == reason
        assert "qpic" not in result.text and "no-store" in result.headers["cache-control"]
    async with session_scope() as db:
        row = await db.get(MessageAttachment, aid)
        row.platform_ref = dict(row.platform_ref, receiver="10002")
        await db.commit()
    assert (await logged_in.client.get(url)).headers["X-Ling-Preview"] == "wrong_route"


async def test_preview_cannot_reopen_deleted_evidence_via_raw_source(logged_in, monkeypatch):
    from ling.infra.models import MediaEvidenceRow

    _, connector, aid, mid, sid, attachment = await _photo(logged_in)
    url = (await attachment())["preview_url"]

    async def unexpected(*args, **kwargs):
        pytest.fail("a lost dependency must not fall back to the platform URL")

    monkeypatch.setattr(connector, "fetch_media", unexpected)
    async with session_scope() as db:
        row = await db.get(MessageAttachment, aid)
        evidence = MediaEvidenceRow(
            id="med_removed", window_id=sid, actor_id=row.actor_id, subject_id=logged_in.subject_id,
            source_event_id=f"message:{mid}", dedupe_key="original", kind="image", media_ref="file:/expired",
        )
        db.add(evidence)
        await db.flush()
        row.evidence_id = evidence.id
        row.platform_ref = dict(row.platform_ref, evidence_bound=True)
        await db.flush()
        await db.delete(evidence)
        await db.commit()
    assert (await attachment())["preview_status"] == "evidence_lost"
    result = await logged_in.client.get(url)
    assert result.status_code == 404 and result.headers["X-Ling-Preview"] == "evidence_lost"


async def test_preview_revoked_window_during_download_returns_opaque_404(logged_in, monkeypatch):
    from ling.infra.models import Window

    _, connector, _, _, sid, attachment = await _photo(logged_in)
    url = (await attachment())["preview_url"]

    async def fetch(ref):
        async with session_scope() as db:
            window = await db.get(Window, sid)
            window.actor_id = "another_persona"
            await db.commit()
        return b"GIF89a-access-changed", "image/gif"

    monkeypatch.setattr(connector, "fetch_media", fetch)
    result = await logged_in.client.get(url)
    assert result.status_code == 404 and "X-Ling-Preview" not in result.headers
    assert b"access-changed" not in result.content
