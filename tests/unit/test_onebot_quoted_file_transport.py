"""No real QQ requests: check the exact packet action, fixed public-IP GET and byte bound."""
from __future__ import annotations

import asyncio
import socket

import httpx
import pytest
from connectors.onebot.connector import OneBotV11Connector
from connectors.onebot.settings import OneBotConfig


class Stream(httpx.AsyncByteStream):
    def __init__(self, *parts: bytes):
        self.parts = parts
        self.n = 0
        self.closed = False

    def __aiter__(self):
        return self

    async def __anext__(self):
        if self.n == len(self.parts):
            raise StopAsyncIteration
        part = self.parts[self.n]
        self.n += 1
        return part

    async def aclose(self):
        self.closed = True


HOST = "files.example.test"
URL = "https://" + HOST + "/d?sig=secret-example"
FILE_ID = "ce89b893-2740-4c47-8146-ef4cf9482e16"


def client(monkeypatch, *, location=URL):
    c = OneBotV11Connector(OneBotConfig())

    async def action(name, params):
        assert name == "get_group_file_url" and params == {"group_id": "222", "file_id": FILE_ID}
        return {"url": location}

    monkeypatch.setattr(c, "_call", action)
    return c


def intercept(monkeypatch, *, status=200, parts=(b"text",), headers=None, addresses=("8.8.8.8",)):
    requests = []
    stream = Stream(*parts)

    async def resolver(host, port, **kwargs):
        assert host == HOST + "." and port == 443
        return [(socket.AF_INET, socket.SOCK_STREAM, 6, "", (ip, 443)) for ip in addresses]

    async def exchange(self, req):
        requests.append(req)
        return httpx.Response(status, headers=headers, stream=stream, request=req)

    monkeypatch.setattr(asyncio.get_running_loop(), "getaddrinfo", resolver)
    monkeypatch.setattr(httpx.AsyncHTTPTransport, "handle_async_request", exchange)
    return requests, stream


async def read(c, *, file_id=FILE_ID, group_id="222", limit=32):
    return await c.fetch_quoted_file(file_id=file_id, group_id=group_id, max_bytes=limit)


@pytest.mark.asyncio
@pytest.mark.parametrize("group_id", ["", "not-a-group", "https://example.test", "222@example.test"])
async def test_missing_or_invalid_group_does_not_call_napcat(monkeypatch, group_id):
    from ling.ports.channel import AttachmentReadError

    c = client(monkeypatch)
    async def forbidden(*a):
        pytest.fail("group action must have the actual numeric group ID")
    monkeypatch.setattr(c, "_call", forbidden)
    with pytest.raises(AttachmentReadError) as caught:
        await read(c, group_id=group_id)
    assert caught.value.state == "channel_unavailable"


@pytest.mark.asyncio
async def test_default_packet_file_pins_public_ip_and_strips_api_credentials(monkeypatch):
    c = client(monkeypatch)
    requests, stream = intercept(monkeypatch)
    assert await read(c) == b"text"
    req = requests.pop()
    assert req.url.host == "8.8.8.8" and req.headers["host"] == HOST
    assert req.extensions["sni_hostname"] == HOST and req.url.query == b"sig=secret-example"
    assert "authorization" not in req.headers and "cookie" not in req.headers
    assert stream.closed


@pytest.mark.asyncio
async def test_history_cursor_advances_through_own_private_messages_without_creating_a_contact(monkeypatch):
    c = OneBotV11Connector(OneBotConfig(self_id="1234"))
    calls = []

    async def action(name, args):
        assert name == "get_friend_msg_history" and args["user_id"] == 5555
        calls.append(args.get("message_seq"))
        common = {"message_type": "private", "sub_type": "friend", "post_type": "message",
                  "self_id": 1234, "message": "历史", "raw_message": "历史"}
        if len(calls) == 1:
            return {"messages": [dict(common, time=120, message_id=6, user_id=1234, target_id=5555, message_seq=9)]}
        return {"messages": [dict(common, time=90, message_id=5, user_id=5555, message_seq=8)]}

    monkeypatch.setattr(c, "_call", action)
    rows, coverage = await c.conversation_archive("5555", 100, private=True)
    assert coverage == "reached_start" and calls == [None, 9]
    c.normalize_recovery(rows[1])
    assert "5555" not in c._known_friend_ids


@pytest.mark.asyncio
async def test_group_video_stream_keeps_hard_budget_and_separate_text_policy(monkeypatch):
    from ling.ports.channel import AttachmentReadError

    c = client(monkeypatch)
    payload = b"v" * (70 * 1024)
    requests, stream = intercept(monkeypatch, parts=(payload,), headers={"Content-Type": "video/webm"})
    assert await c.fetch_group_video(file_id=FILE_ID, group_id="222", max_bytes=len(payload)) == payload
    assert stream.closed and len(requests) == 1 and "authorization" not in requests[0].headers
    for mime, parts, state, n in [
        ("video/mp4", (b"v" * 16, b"v" * 17, b"never"), "too_large", 2),
        ("application/zip", (payload,), "unsupported_type", 0),
    ]:
        _, stream = intercept(monkeypatch, parts=parts, headers={"Content-Type": mime})
        with pytest.raises(AttachmentReadError) as caught:
            await c.fetch_group_video(file_id=FILE_ID, group_id="222", max_bytes=32)
        assert caught.value.state == state and stream.n == n and stream.closed
    _, stream = intercept(monkeypatch, parts=(payload,), headers={"Content-Type": "video/mp4"})
    with pytest.raises(AttachmentReadError) as caught:
        await read(c, limit=len(payload))
    assert caught.value.state == "not_text" and not stream.n


@pytest.mark.asyncio
async def test_slash_uuid_stays_an_opaque_group_action_argument(monkeypatch):
    c = client(monkeypatch)
    calls = []

    async def action(name, params):
        calls.append((name, params["file_id"]))
        return {"url": URL}

    monkeypatch.setattr(c, "_call", action)
    intercept(monkeypatch)
    assert await read(c, file_id="/" + FILE_ID) == b"text"
    assert calls == [("get_group_file_url", "/" + FILE_ID)]


@pytest.mark.asyncio
@pytest.mark.parametrize("bad", [
    "/tmp/x", "file:///a", "https://127.0.0.1/a", "https://[::1]/a", "https://intranet.local/a",
    "http://" + HOST, "https://" + HOST + ":9443/a", "https://secret@" + HOST,
    "https://" + HOST + "/d#secret", "https://" + HOST + "/d\\x",
])
async def test_bad_location_never_dials(monkeypatch, bad):
    from ling.ports.channel import AttachmentReadError
    requests, _ = intercept(monkeypatch)
    with pytest.raises(AttachmentReadError):
        await read(client(monkeypatch, location=bad))
    assert not requests


@pytest.mark.asyncio
@pytest.mark.parametrize("file_id", [None, "", "notes.md", "/tmp/file", "https://host/file", "../x", "abc\x00def"])
async def test_only_opaque_id_sent_to_packet(monkeypatch, file_id):
    from ling.ports.channel import AttachmentReadError
    c = client(monkeypatch)
    async def forbidden(*a):
        pytest.fail("invalid file_id sent")
    monkeypatch.setattr(c, "_call", forbidden)
    with pytest.raises(AttachmentReadError):
        await read(c, file_id=file_id)


@pytest.mark.asyncio
async def test_mixed_public_private_dns_rejected(monkeypatch):
    from ling.ports.channel import AttachmentReadError
    requests, _ = intercept(monkeypatch, addresses=("8.8.8.8", "127.0.0.1"))
    with pytest.raises(AttachmentReadError):
        await read(client(monkeypatch))
    assert not requests


@pytest.mark.asyncio
@pytest.mark.parametrize(("status", "headers", "state", "chunks"), [
    (200, {"content-length": "1000"}, "too_large", 0),
    (200, {"content-length": "2"}, "too_large", 2),
    (200, {"content-encoding": "gzip"}, "failed", 0),
    (302, {"location": "https://evil.test"}, "failed", 0),
    (404, {}, "failed", 0),
    (410, {}, "failed", 0),
    (200, {"content-type": "text/html; charset=utf-8"}, "failed", 0),
    (200, {"content-type": "image/png"}, "not_text", 0),
])
async def test_response_bound_and_no_redirect(monkeypatch, status, headers, state, chunks):
    from ling.ports.channel import AttachmentReadError
    reqs, stream = intercept(monkeypatch, status=status, headers=headers, parts=(b"abc", b"def", b"extra"))
    with pytest.raises(AttachmentReadError) as caught:
        await read(client(monkeypatch), limit=4)
    assert caught.value.state == state
    assert len(reqs) == 1 and stream.n == chunks and stream.closed


@pytest.mark.asyncio
async def test_action_error_not_expired_on_generic_failure(monkeypatch):
    from ling.ports.channel import AttachmentReadError, ChannelError, ChannelErrorKind
    c = client(monkeypatch)
    async def action(*a):
        raise ChannelError(ChannelErrorKind.rejected, "not found unrelated or invalid parameter")
    monkeypatch.setattr(c, "_call", action)
    with pytest.raises(AttachmentReadError) as caught:
        await read(c)
    assert caught.value.state == "failed"


@pytest.mark.asyncio
@pytest.mark.parametrize(("detail", "state"), [
    ("real fileUUID not found!", "expired"),
    ("real fileUUID not found! (other)", "failed"),
    ("packetBackend不可用，请参照文档；这里是可能有敏感内容的堆栈", "channel_unavailable"),
])
async def test_verified_packet_error_shape_is_classified_without_disclosing_details(detail, state):
    from ling.ports.channel import AttachmentReadError

    def answer(request):
        assert request.url.path == "/get_group_file_url"
        return httpx.Response(200, json={"status": "failed", "retcode": 200, "wording": detail})
    async with httpx.AsyncClient(transport=httpx.MockTransport(answer)) as http:
        c = OneBotV11Connector(OneBotConfig(), http=http)
        with pytest.raises(AttachmentReadError) as caught:
            await read(c)
    assert caught.value.state == state
    assert detail not in str(caught.value)


@pytest.mark.asyncio
@pytest.mark.parametrize("action", ["get_group_file_url", "get_msg"])
async def test_platform_lookup_is_also_byte_bounded(action):
    from connectors.onebot.quoted_file import CONTROL_BYTES, MESSAGE_BYTES

    from ling.ports.channel import ChannelError

    limit = MESSAGE_BYTES if action == "get_msg" else CONTROL_BYTES
    stream = Stream(b"x" * limit, b"y", b"surplus")
    async with httpx.AsyncClient(transport=httpx.MockTransport(
        lambda req: httpx.Response(200, stream=stream)
    )) as http:
        c = OneBotV11Connector(OneBotConfig(), http=http)
        with pytest.raises(ChannelError):
            await c._call(action, {"message_id": "1"} if action == "get_msg" else {"group_id": "1", "file_id": FILE_ID})
    assert stream.n == 2 and stream.closed


@pytest.mark.asyncio
async def test_timeout_has_no_id_refresh_and_no_private_error_text(monkeypatch):
    from ling.ports.channel import AttachmentReadError

    async def timeout(url, limit):
        raise httpx.ReadTimeout("contains-private-location")

    monkeypatch.setattr("connectors.onebot.quoted_file._download", timeout)
    with pytest.raises(AttachmentReadError) as caught:
        await read(client(monkeypatch))
    assert caught.value.state == "timeout"
    assert "private" not in str(caught.value)
