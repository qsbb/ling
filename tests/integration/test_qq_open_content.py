"""A direct open selects a registered visible object; no reply, @, or second intent call."""
import pytest
from sqlalchemy import select

from ling.domains.media.text_reader import MAX_BYTES
from ling.infra.db import session_scope
from ling.infra.models import MessageAttachment, Window
from ling.kernel.qq_open_content import open_content
from tests.integration.test_onebot_loop import (
    GROUP,
    FakeOneBot,
    _bind,
    _event_body,
    _grant_inbound,
    _install,
    _post,
)

pytestmark = pytest.mark.w0_web


async def test_open_exact_visible_markdown_without_reply_or_mention(logged_in, monkeypatch):
    connector = _install(logged_in, FakeOneBot())
    await _bind(logged_in)
    await _grant_inbound(logged_in)
    calls = []

    async def fetch(**kwargs):
        calls.append(kwargs)
        return b"One visible observation."

    async def forbidden(*args, **kwargs):
        pytest.fail("A visible item already selected by the current main model needs no intent call.")

    monkeypatch.setattr(connector, "fetch_quoted_file", fetch)
    monkeypatch.setattr("ling.kernel.quote_resolver.choose_quoted_files", forbidden)
    async def post(mid, file_id):
        resp = await _post(logged_in, _event_body(
            message_id=mid, message_type="group", group_id=int(GROUP), sub_type="normal",
            message=[{"type":"file", "data":{"file":"same.md","file_id":file_id,"file_size":"24"}}],
            raw_message="",
        ))
        assert resp.status_code == 200, resp.text
        return resp.json()["message_id"]

    first = await post(77881, "opaque-first")
    second = await post(77882, "opaque-second")
    assert not calls
    async with session_scope() as session:
        a, b = [await session.scalar(select(MessageAttachment).where(MessageAttachment.message_id == mid))
                for mid in (first, second)]
        window = await session.get(Window, b.window_id)

        async def read(mid, attachment, receiver="10001"):
            return await open_content(session, window=window, receiver_account_ref=receiver,
                                      connector=connector, platform_message_id=mid, attachment_id=attachment)

        assert not (await read("77882", a.id)).body
        assert not (await read("77881", b.id)).body
        assert not (await read("77882", b.id, "9999")).body
        assert not calls
        got = await read("77882", b.id)
        assert (got.state, got.body, got.message_id, got.attachment_id) == (
            "readable", "One visible observation.", second, b.id,
        )
        assert calls == [dict(file_id="opaque-second", group_id=GROUP, max_bytes=MAX_BYTES)]
        await session.refresh(a)
        await session.refresh(b)
        assert a.read_at is None and b.read_at is not None
        assert b.text_excerpt is None and "visible observation" not in repr(got)


async def test_clickable_public_link_uses_exact_authored_address_only(logged_in, monkeypatch):
    from ling.capabilities.web_read import PublicWebPage

    connector = _install(logged_in, FakeOneBot())
    await _bind(logged_in)
    await _grant_inbound(logged_in)
    urls = []

    async def read_page(url):
        urls.append(url)
        return PublicWebPage("活动安排", url, "纸灯活动改在周六。", False)

    monkeypatch.setattr("ling.capabilities.web_read.read_public_page", read_page)
    sent = await _post(logged_in, _event_body(
        message_id=77885, message_type="group", group_id=int(GROUP), sub_type="normal",
        message=[{"type": "text", "data": {"text": (
            "链接 https://events.example.test/schedule。另一个是 "
            "https://events.example.test/private?token=SECRET_FIXTURE"
        )}}],
        raw_message="",
    ))
    assert sent.json()["accepted"] and not urls
    async with session_scope() as session:
        rows = list((await session.scalars(select(MessageAttachment))).all())
        assert len(rows) == 1 and rows[0].kind == "link"
        item = rows[0]
        assert item.display_name == "events.example.test"
        assert ".example.test" not in str(item.platform_ref) and "SECRET_FIXTURE" not in str(item.platform_ref)
        window = await session.get(Window, item.window_id)

        async def open_link(mid):
            return await open_content(
                session, window=window, receiver_account_ref="10001", connector=connector,
                platform_message_id=mid, attachment_id=item.id,
            )

        assert (await open_link("99999")).state == "unavailable" and not urls
        opened = await open_link("77885")
        assert opened.state == "readable" and opened.body == "纸灯活动改在周六。"
        assert urls == ["https://events.example.test/schedule"]
        assert item.text_excerpt is None and opened.body not in repr(opened)
