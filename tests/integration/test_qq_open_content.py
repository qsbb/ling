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


async def test_same_open_action_for_picture_voice_video_and_forward(logged_in, monkeypatch):
    from types import SimpleNamespace

    from ling.domains.media.describe import MediaDescriber, VideoRead
    from ling.infra.asr_jobs import AsrJob
    from ling.infra.models import MediaEvidenceRow, Message, utcnow
    from ling.settings.window_policy import FixedConfigReader

    fake = FakeOneBot()
    connector = _install(logged_in, fake)
    await _bind(logged_in)
    await _grant_inbound(logged_in)
    calls = []

    async def get_forward(ids, *, opened=False):
        calls.append(("forward", ids))
        return ["[合并转发记录(共1条):\n群友：转发里的路线已调整\n]"]

    async def get_bytes(ref):
        calls.append(("bytes", ref))
        return b"dummy-video", "video/mp4"

    async def describe_video(self, evidence, *, mode):
        assert await self._fetch(evidence.media_ref) == (b"dummy-video", "video/mp4")
        calls.append(("video-mode", mode))
        return VideoRead("画面是一条湖边路", mode="frames", frames=4)

    monkeypatch.setattr(connector, "_expand_forwards", get_forward)
    monkeypatch.setattr(connector, "fetch_media", get_bytes)
    monkeypatch.setattr(MediaDescriber, "describe_video", describe_video)

    payloads = {
        77901: ("image", {"file": "photo"}, "image"),
        77902: ("record", {"file": "voice.silk"}, "audio"),
        77903: ("video", {"file": "clip.mp4"}, "video"),
        77904: ("forward", {"id": "forward-exact"}, "forward"),
    }
    for mid, (segment, data, _) in payloads.items():
        incoming = await _post(logged_in, _event_body(
            message_id=mid, message_type="group", group_id=int(GROUP), sub_type="normal",
            message=[{"type": segment, "data": data}], raw_message="",
        ))
        assert incoming.json()["accepted"], incoming.text
    assert not calls  # The observable cost is zero downloads or transcriptions on ingress.
    assert not [x for x in fake.sent if x["action"] in {"send_group_msg", "get_forward_msg"}]

    async with session_scope() as session:
        rows = {a.kind: a for a in (await session.scalars(select(MessageAttachment))).all()}
        w = await session.get(Window, rows["video"].window_id)
        image = await session.get(MediaEvidenceRow, rows["image"].evidence_id)
        image.description = "一幅手绘路线图"
        image.description_origin = "model_inference"
        audio = await session.get(Message, rows["audio"].message_id)
        await session.flush()

        async def read(kind, mid):
            return await open_content(
                session, window=w, receiver_account_ref="10001", connector=connector,
                platform_message_id=str(mid), attachment_id=rows[kind].id,
                router=SimpleNamespace(quota=None),
                config_reader=FixedConfigReader(SimpleNamespace(
                    resolve_profile=lambda _: SimpleNamespace(usable=True, enabled=True),
                    binding=lambda _: None,
                )),
            )

        opened = await read("image", 77901)
        assert opened.state == "readable" and "推断" in opened.body and "手绘路线图" in opened.body
        assert (await read("audio", 77902)).state == "no_transcript"
        session.add(AsrJob(
            id="fixture-read-only-existing-receipt", actor_id=w.actor_id, subject_id=audio.sender_subject_id,
            window_id=w.id, mode="send", state="succeeded", request_key="fixture-77902", fingerprint="fixture-source-fprint",
            source_message_id=audio.id, queued_at=utcnow(), text="语音里说从北边入口集合。",
            payload={
                "envelope": {"connector_instance": connector.instance_id, "external_event_id": "10001:77902"},
                "audio": [{"evidence_id": rows["audio"].evidence_id}],
            },
            result={"audio": [{"text": "语音里说从北边入口集合。"}]},
        ))
        await session.flush()
        audio_result = await read("audio", 77902)
        assert audio_result.state == "readable" and "北边入口" in audio_result.body
        forward = await read("forward", 77904)
        assert forward.state == "readable" and "转发里的路线已调整" in forward.body
        assert calls == [("forward", ["forward-exact"])]
        video = await read("video", 77903)
        assert video.state == "readable" and "湖边路" in video.body and "不代表看完" in video.body
        assert calls[-2:] == [("bytes", "clip.mp4"), ("video-mode", "frames")]

    assert not [x for x in fake.sent if x["action"] == "send_group_msg"]


async def test_fresh_group_voice_uses_asr_as_read_only_not_send(logged_in, monkeypatch):
    import io
    import shutil
    import wave
    from types import SimpleNamespace

    if not shutil.which("ffmpeg"):
        pytest.skip("the actual QQ audio preparation path depends on ffmpeg")

    from ling.infra.asr_jobs import AsrCallReservation, AsrJob
    from ling.ports.config import EffectiveConfig, ProviderConfig
    from ling.settings.window_policy import FixedConfigReader

    fake = FakeOneBot()
    connector = _install(logged_in, fake)
    await _bind(logged_in)
    await _grant_inbound(logged_in)
    open_calls = []

    content = io.BytesIO()
    with wave.open(content, "wb") as wav:
        wav.setnchannels(1)
        wav.setsampwidth(2)
        wav.setframerate(16000)
        wav.writeframes(b"\x00\x10\x00\xf0" * 16000)

    async def fetch(ref):
        open_calls.append(ref)
        return content.getvalue(), "audio/wav"

    async def transcribe(req, *, call):
        assert req.model_id == "fixture-asr" and req.audio.content.startswith(b"RIFF")
        async with session_scope() as concurrent:
            reservation = await concurrent.get(AsrCallReservation, (call.operation_id, 1, 0))
            assert reservation and reservation.seconds == 2
        return SimpleNamespace(text="请从后面的小门进。")

    async def provider(*args, **kwargs):
        return SimpleNamespace(
            ok=True, model_id="fixture-asr", provider_id="fixture-tts",
            provider=SimpleNamespace(transcribe=transcribe), capabilities=SimpleNamespace(file_transcription=True),
        )

    monkeypatch.setattr(connector, "fetch_media", fetch)
    monkeypatch.setattr("ling.kernel.qq_voice_open.build_asr_provider", provider)
    got = await _post(logged_in, _event_body(
        message_id=77905, message_type="group", group_id=int(GROUP), sub_type="normal",
        message=[{"type": "record", "data": {"file": "new-voice.silk"}}], raw_message="",
    ))
    assert got.json()["accepted"] and not open_calls
    async with session_scope() as session:
        a = await session.scalar(select(MessageAttachment).where(MessageAttachment.kind == "audio"))
        w = await session.get(Window, a.window_id)
        assert await session.scalar(select(AsrJob)) is None
        result = await open_content(
            session, window=w, receiver_account_ref="10001", connector=connector,
            platform_message_id="77905", attachment_id=a.id, asr_secret_box=logged_in.app.state.secret_box,
            config_reader=FixedConfigReader(EffectiveConfig(
                revision=4, providers={"fixture-tts": ProviderConfig(
                    provider_id="fixture-tts", kind="siliconflow_asr", extra={"asr_daily_seconds": 2},
                )},
            )),
        )
        assert result.state == "readable" and "小门" in result.body
        assert open_calls == ["new-voice.silk"]
        asr = await session.scalar(select(AsrJob))
        assert asr and asr.mode == "observe" and asr.submission == "suppressed"
        assert asr.state == "succeeded" and not (asr.text or asr.payload or asr.result)

    # A successful transcript must not trigger a separate automatic vision request.
    from ling import worker

    async def unexpected_window(window):
        pytest.fail("An audio-only window should not be selected for image description")

    monkeypatch.setattr(worker, "get_settings", lambda: logged_in.settings)
    monkeypatch.setattr(worker, "_MEMORY_ROUTER", object())
    monkeypatch.setattr(worker, "_connector_for_window", unexpected_window)
    await worker.handle_media_describe({})
    assert open_calls == ["new-voice.silk"]

    assert not [x for x in fake.sent if x["action"] == "send_group_msg"]
