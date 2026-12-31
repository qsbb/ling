"""An authenticated viewer and a deliberate QQ open share the same verified source, never a read receipt."""
import asyncio
import json
import shutil
import subprocess
import tempfile
from types import SimpleNamespace

import pytest
from sqlalchemy import select

from ling.domains.media.chat_video import verified_mime
from ling.domains.media.describe import VisualReader
from ling.domains.media.video import MAX_CHAT_VIDEO_BYTES, MAX_VIDEO_BYTES
from ling.infra.db import session_scope
from ling.infra.models import Message, MessageAttachment, Window, utcnow
from ling.kernel.qq_browse import QQBrowse
from ling.kernel.qq_open_content import open_content
from ling.kernel.qq_viewport import QQViewport
from ling.ports.channel import AttachmentReadError, ChannelErrorKind, MediaFetchError
from ling.settings.window_policy import FixedConfigReader
from tests.integration.test_onebot_loop import (
    GROUP,
    _bind,
    _event_body,
    _grant_inbound,
    _install,
    _post,
)
from tests.integration.test_platform_attachment_timeline import PreviewBot

pytestmark = pytest.mark.w0_web


@pytest.fixture
def clip(tmp_path):
    if not shutil.which("ffmpeg"):
        pytest.skip("requires ffmpeg")
    path = tmp_path / "test.mp4"
    subprocess.run(["ffmpeg", "-v", "error", "-f", "lavfi", "-i", "color=color=green:size=64x48:duration=3",
                    "-vcodec", "mpeg4", str(path)], check=True)
    return path.read_bytes()


async def _setup(env, *, kind="file", filename="test.MP4", size=30 * 1024 * 1024):
    connector = _install(env, PreviewBot())
    await _bind(env)
    data = {"file": filename, "file_id": "fileA", "file_size": size}
    if kind != "file":
        data["url"] = "https://gchat.qpic.cn/old"
    raw = _event_body(message_id=74403, message_type="group", group_id=int(GROUP), sub_type="normal",
                      message=[{"type": kind, "data": data}], raw_message="")
    result = await _post(env, raw)
    mid = result.json()["message_id"]
    async with session_scope() as db:
        row = await db.scalar(select(MessageAttachment).where(MessageAttachment.message_id == mid))
        sid = row.window_id
    listing = await env.client.get(f"/v1/sessions/{sid}/messages")
    assert "fileA" not in listing.text and "qpic" not in listing.text
    msg = next(it for it in listing.json()["messages"] if it["message_id"] == mid)
    return connector, json.loads(raw), row, msg["attachments"][0]


@pytest.mark.parametrize("kind", ["file", "video"])
async def test_video_click_real_range_and_in_flight_recall(logged_in, monkeypatch, clip, kind):
    connector, _, row, card = await _setup(logged_in, kind=kind)
    assert card["kind"] == "video" and card["attachment_id"] == row.id
    path = card["preview_url"]
    calls = []

    async def fetch(*args, **kwargs):
        calls.append((args, kwargs))
        if len(calls) == 2:
            async with session_scope() as db:
                (await db.get(Message, row.message_id)).retracted_at = utcnow()
        if kind == "file":
            assert kwargs == {"file_id": "fileA", "group_id": GROUP, "max_bytes": MAX_CHAT_VIDEO_BYTES}
            return clip
        return clip, "application/octet-stream"

    monkeypatch.setattr(connector, "fetch_group_video" if kind == "file" else "fetch_media", fetch)
    partial = await logged_in.client.get(path, headers={"Range": "bytes=4-11"})
    assert partial.status_code == 206 and partial.content == clip[4:12]
    assert partial.headers["content-type"] == "video/mp4" and "no-store" in partial.headers["cache-control"]
    assert partial.headers["content-range"] == f"bytes 4-11/{len(clip)}"
    assert (await logged_in.client.get(path)).status_code == 404
    assert (await logged_in.client.get(path)).status_code == 404 and len(calls) == 2
    async with session_scope() as db:
        assert (await db.get(MessageAttachment, row.id)).read_state == "not_requested"


@pytest.mark.parametrize("filename,size", [("sample.mp4.txt", 12), ("evil.exe", 120), ("huge.mp4", MAX_CHAT_VIDEO_BYTES + 1)])
async def test_reject_other_files_and_declared_oversize_before_download(logged_in, monkeypatch, filename, size):
    connector, _, row, card = await _setup(logged_in, filename=filename, size=size)
    monkeypatch.setattr(connector, "fetch_group_video", lambda **kw: pytest.fail("unexpected download"))
    if size <= MAX_CHAT_VIDEO_BYTES:
        assert not card["preview_url"] and card["kind"] == "file"
    path = f"/v1/sessions/{row.window_id}/messages/{row.message_id}/attachments/{row.id}/preview"
    response = await logged_in.client.get(path)
    assert response.status_code == 404
    if size > MAX_CHAT_VIDEO_BYTES:
        assert response.headers["X-Ling-Preview"] == "oversize"


async def test_video_requires_real_stream_and_cleans_on_failure_and_cancellation(clip, monkeypatch, tmp_path):
    from ling.domains.media import chat_video

    monkeypatch.setattr(tempfile, "tempdir", str(tmp_path))
    assert await verified_mime(clip, name="clip.mp4") == "video/mp4"
    for data, name in [(b"not a video", "file.mp4"), (b"\0\0\0\x18ftypisom0000", "file.mp4"), (clip, "file.webm")]:
        with pytest.raises(AttachmentReadError):
            await verified_mime(data, name=name)
    assert not list(tmp_path.glob("ling-qq-video-*"))

    async def cancelled(*args, **kwargs):
        assert list(tmp_path.glob("ling-qq-video-*/clip"))
        raise asyncio.CancelledError

    monkeypatch.setattr(chat_video, "_run_decoder", cancelled)
    with pytest.raises(asyncio.CancelledError):
        await verified_mime(clip)
    assert not list(tmp_path.glob("ling-qq-video-*"))


async def test_group_file_open_requires_choice_permission_and_samples_large_video(logged_in, monkeypatch, clip):
    connector, _, row, _ = await _setup(logged_in)
    calls = []
    async def fetch(**kw):
        calls.append("download")
        return clip.ljust(MAX_VIDEO_BYTES + 1, b"\0")

    async def ask(self, **kwargs):
        assert kwargs["images"] and not kwargs.get("videos")
        calls.append("sample")
        return "绿色画面"

    monkeypatch.setattr(connector, "fetch_group_video", fetch)
    monkeypatch.setattr(VisualReader, "_ask", ask)
    async with session_scope() as db:
        w = await db.get(Window, row.window_id)
        view = QQViewport(w.id, w.actor_id, connector.instance_id, "10001")
        page = await view.navigate(db)
        assert page["messages"][-1]["attachments"][0]["kind"] == "video"
        async def choose():
            return await open_content(
                db, window=w, receiver_account_ref="10001", connector=connector,
                platform_message_id="74403", attachment_id=row.id, router=SimpleNamespace(quota=None),
                config_reader=FixedConfigReader(SimpleNamespace(
                    resolve_profile=lambda _: SimpleNamespace(usable=True, enabled=True),
                )),
            )

        denied = await choose()
        assert denied.state == "consent_required" and not calls
        await _grant_inbound(logged_in)
        seen = await choose()
        assert seen.state == "readable" and "绿色画面" in seen.body and calls == ["download", "sample"]
        assert (await db.get(MessageAttachment, row.id)).text_excerpt is None

        async def revoked(**kw):
            await _grant_inbound(logged_in, granted=False)
            return clip

        monkeypatch.setattr(connector, "fetch_group_video", revoked)
        denied = await choose()
        assert denied.state == "unavailable" and not denied.body and calls.count("sample") == 1


async def test_file_preview_can_refresh_expired_id_only_for_the_same_original(logged_in, monkeypatch, clip):
    connector, event, _, card = await _setup(logged_in)
    selected = []

    async def fetch(**kwargs):
        selected.append(kwargs["file_id"])
        if kwargs["file_id"] == "fileA":
            raise AttachmentReadError("expired")
        return clip

    async def original(mid):
        assert mid == str(event["message_id"])
        return event

    data = event["message"][0]["data"]
    data["file_id"] = "fileB"
    monkeypatch.setattr(connector, "fetch_group_video", fetch)
    monkeypatch.setattr(connector, "original_message", original)
    assert (await logged_in.client.get(card["preview_url"])).content == clip
    data["file"] = "other.mp4"
    assert (await logged_in.client.get(card["preview_url"])).status_code == 404
    assert selected == ["fileA", "fileB", "fileA"]


async def test_direct_dialogue_waits_for_explicit_video_selection_and_receives_only_frames(logged_in, monkeypatch, clip):
    connector, _, row, _ = await _setup(logged_in)
    await _grant_inbound(logged_in)
    reads = []

    async def fetch(**kwargs):
        reads.append(kwargs["file_id"])
        return clip

    monkeypatch.setattr(connector, "fetch_group_video", fetch)
    config = SimpleNamespace(
        providers={}, slots={}, test_mode=False,
        resolve_profile=lambda _: SimpleNamespace(provider_id=None, model_id=None, enabled=True,
                                                 slot=None, usable=False, requested_model_id=None,
                                                 requested_provider_id=None),
    )
    async with session_scope() as db:
        window = await db.get_one(Window, row.window_id)
        reader = QQBrowse(window, "10001", connector, SimpleNamespace(quota=None), config)
    reader.batch_media_mids = {"74403"}
    screen = await reader.initial()
    assert "test.MP4" in screen[0].content and not reads and not reader.take_originals()
    opened = json.loads(await reader.open({"message_id": "74403", "item_number": 1}))
    assert opened["state"] == "original_attached" and reads == ["fileA"]
    part, = reader.take_originals()
    assert part.images and not part.videos and "无音轨" in part.content


async def test_expired_preview_renews_only_the_exact_original(logged_in, monkeypatch):
    connector, event, row, card = await _setup(logged_in, kind="image")
    fresh = "https://gchat.qpic.cn/new"
    event["message"][0]["data"]["url"] = fresh
    seen = []

    async def fetch(url):
        seen.append(url)
        if url != fresh:
            raise MediaFetchError(ChannelErrorKind.rejected, "denied", called=True, code="media_http_error", http_status=403)
        return b"GIF89a-original", "image/gif"

    async def original(mid):
        assert mid == str(event["message_id"])
        return event

    monkeypatch.setattr(connector, "fetch_media", fetch)
    monkeypatch.setattr(connector, "original_message", original)
    response = await logged_in.client.get(card["preview_url"])
    assert response.content == b"GIF89a-original" and len(seen) == 2
    event["group_id"] += 1
    assert (await logged_in.client.get(card["preview_url"])).status_code == 404
    assert seen.count(fresh) == 1
