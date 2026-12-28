"""Public wire vectors and a local duplex speech peer, with no microphone or cloud key."""

import asyncio
import json
import struct
from pathlib import Path

import httpx
import pytest
from pydantic import ValidationError
from websockets.asyncio.client import connect
from websockets.asyncio.server import serve

from ling.contracts.voice_calls import (
    DOWN_HZ,
    PROTOCOL,
    UP_HZ,
    AudioCursor,
    AudioPacket,
    Bind,
    ControlFrame,
    ImportVoice,
    Ready,
)
from ling.models import bailian_call as ba
from ling.ports.speech import (
    AudioFrame,
    AudioSpec,
    SpeechCall,
    SpeechError,
    SpeechErrorKind,
    StreamingAsrOptions,
)
from ling.ports.voice_calls import CallVoice, Phrase

VECTORS = json.loads((Path(__file__).parents[2] / "contracts/voice-calls/vectors.json").read_text())
CALL = SpeechCall("op", "attempt", "window", None, 1)
BASE = "https://ws-demo.cn-beijing.maas.aliyuncs.com"
SPEC = AudioSpec("audio/pcm", "raw", "pcm_s16le", 16000, 1)


def test_cross_platform_numbers_and_client_controls():
    for v in VECTORS["audio_vectors"]:
        packet = AudioPacket(
            v["stream_id"],
            v["seq"],
            v["start_sample"],
            struct.pack("<" + "h" * len(v["pcm_i16"]), *v["pcm_i16"]),
        )
        assert packet.encode().hex() == v["hex"]
        assert AudioPacket.decode(bytes.fromhex(v["hex"]), uplink=v["direction"] == "up") == packet

    for setup in VECTORS["setup"].values():
        bound = setup[1]["s"]
        assert bound["type"] == "bound" and bound["protocol"] == PROTOCOL
        assert bound["up_hz"] == bound["mic_window"] == UP_HZ and bound["down_hz"] == DOWN_HZ
        assert bound["capture"] is setup[2]["c"]["capture"] is True
        assert bound["ttl_ms"] > 0 and bound["captions"]
    for trace in VECTORS["traces"]:
        for step in VECTORS["setup"][trace["setup"]] + trace["steps"]:
            if "c" not in step:
                continue
            event = step["c"]
            schema = {"bind": Bind, "ready": Ready}.get(event["type"], ControlFrame)
            frame = schema.model_validate_json(json.dumps(event))
            assert frame.model_dump(exclude_none=True) == event


def test_gaps_and_bad_frames_cannot_advance_the_cursor():
    cursor = AudioCursor(7)
    first = AudioPacket(7, 0, 0, bytes(960))
    assert cursor.accept(first)
    assert not cursor.accept(first)
    assert not cursor.accept(AudioPacket(1, 1, 480, bytes(2)))
    for seq, start in ((1, 481), (1, 0), (3, 480)):
        with pytest.raises(ValueError, match="audio_gap"):
            cursor.accept(AudioPacket(7, seq, start, bytes(2)))
    assert cursor.position == 480
    for raw in [
        bytes(14),
        bytes(16),
        bytes(18),
        first.encode()[:-1],
        first.encode(),
        struct.pack(">IIQ", 1, 0, 2**53) + b"\0\0",
    ]:
        with pytest.raises(ValueError, match="invalid_frame"):
            AudioPacket.decode(raw, uplink=True)


@pytest.mark.parametrize("bad", [1, "yes", False, None])
def test_explicit_voice_authorization(bad):
    with pytest.raises(ValidationError):
        ImportVoice.model_validate(
            dict(
                alias="测试",
                source_kind="system",
                voice_id="demo",
                provider_id="demo",
                authorized=bad,
            )
        )


@pytest.mark.parametrize(
    "bad",
    [
        {"type": "playback", "output_id": True, "played_until": 1, "state": "playing"},
        {"type": "playback", "output_id": 2, "played_until": 2**53, "state": "done"},
        {"type": "playback", "output_id": 2, "played_until": 1, "state": "done", "text": "made up"},
        {"type": "hangup", "event_id": "i", "played_until": 1},
        {"type": "mute", "event_id": "i", "muted": 1},
        {"type": "input.text", "event_id": "i", "text": "    "},
        {"type": "input.text", "event_id": "i", "text": "hello", "window_id": "other"},
    ],
)
def test_no_implicit_authority_or_coercion(bad):
    with pytest.raises(ValidationError):
        ControlFrame.model_validate_json(json.dumps(bad))


def audio(voice=None, **kwargs):
    return ba.BailianAudio(
        provider_id="test",
        base_url=BASE + "/api/v1/",
        voice=voice or CallVoice("longanhuan_v3.1", "system"),
        api_key="demo",
        **kwargs,
    )


@pytest.mark.parametrize(
    "bad",
    [
        None,
        "http" + BASE[5:],
        BASE + ".example",
        BASE + "/elsewhere",
        "https://user@" + BASE[8:],
        BASE + "?param=1",
        "https://other.test",
    ],
)
def test_workspace_origin_is_pinned(bad):
    with pytest.raises(SpeechError):
        ba.workspace(bad)


async def test_voice_query_never_returns_training_inputs(monkeypatch):
    output = dict(
        voice_id="private-demo",
        target_model=ba.TTS_MODEL,
        gmt_modified="rev",
        status="OK",
        voice_prompt="private prompt",
        preview_text="preview",
    )

    async def post(self, url, *, headers, json):
        assert url == BASE + "/api/v1/services/audio/tts/customization"
        assert headers == {"Authorization": "Bearer demo"}
        assert json == {
            "model": "voice-enrollment",
            "input": {"action": "query_voice", "voice_id": "private-demo"},
        }
        return httpx.Response(200, json={"output": output})

    monkeypatch.setattr(httpx.AsyncClient, "post", post)
    assert await audio().verify() == ba.TTS_MODEL
    assert await audio(CallVoice("private-demo", "clone")).verify() == "rev"
    for bad in (
        {"target_model": "other"},
        {"voice_id": "other"},
        {"status": "DEPLOYING"},
        {"status": "DELETED"},
        {"gmt_modified": None},
    ):
        old = output.copy()
        output.update(bad)
        with pytest.raises(SpeechError) as exc:
            await audio(CallVoice("private-demo", "design")).verify()
        assert "private" not in str(exc.value)
        output.update(old)


async def read(ws, action):
    msg = json.loads(await ws.recv())
    assert msg["header"]["action"] == action and msg["header"]["streaming"] == "duplex"
    return msg["header"]["task_id"], msg["payload"]


async def emit(ws, task, event, **payload):
    await ws.send(json.dumps({"header": {"event": event, "task_id": task}, "payload": payload}))


async def start(ws, name):
    task, data = await read(ws, "run-task")
    assert data["task_group"] == "audio" and data["task"] == name
    assert data["input"] == {}
    await emit(ws, task, "task-started")
    return task, data


def loopback(monkeypatch, server):
    async def opened(url, **kwargs):
        assert url == "wss://" + BASE[8:] + "/api-ws/v1/inference"
        assert kwargs["additional_headers"] == {"Authorization": "Bearer demo"}
        return await connect(
            f"ws://127.0.0.1:{server.sockets[0].getsockname()[1]}", proxy=None, **kwargs
        )

    monkeypatch.setattr(ba, "Direct", opened)


async def test_synthesize_reuses_socket_only_after_eof_and_cancels_mid_sample(monkeypatch):
    tasks = []
    connections = []
    usages = []

    async def charge(kind, usage, *, complete):
        usages.append((kind, usage.input_tokens, usage.output_tokens, complete))

    async def provider(ws):
        connections.append(ws)
        while len(tasks) < 3:
            task, data = await start(ws, "tts")
            tasks.append(task)
            assert data["model"] == ba.TTS_MODEL
            assert data["parameters"] == {
                "voice": "longanhuan_v3.1",
                "format": "pcm",
                "text_type": "PlainText",
                "sample_rate": 24000,
                "instruction": "轻声",
            }
            assert await read(ws, "continue-task") == (
                task,
                {"input": {"text": "[giggles]好［sighing］"}},
            )
            assert await read(ws, "finish-task") == (task, {"input": {}})
            await ws.send(b"\1")
            if len(tasks) == 2:
                await ws.wait_closed()
                return
            await ws.send(b"\0\2\0")
            await emit(ws, task, "result-generated", usage={"input_tokens": 1, "output_tokens": 3})
            await emit(ws, task, "task-finished", usage={"input_tokens": 2, "output_tokens": 7})

    async with asyncio.timeout(6), serve(provider, "127.0.0.1", 0) as server:
        loopback(monkeypatch, server)
        service = audio(usage=charge)
        phrase = Phrase("好[sighing]", "轻声", "giggles")
        for i in range(3):
            source = service.synthesize(phrase, call=CALL)
            if i == 1:
                assert (await anext(source)).audio == b"\1"
                await source.aclose()
            else:
                chunks = [item async for item in source]
                assert [c.sequence for c in chunks] == [0, 1]
                assert b"".join(c.audio for c in chunks) == b"\1\0\2\0"
        await service.close()
    assert len(connections) == 2
    assert len(set(tasks)) == 3
    assert usages == [("tts", 2, 7, True), ("tts", None, None, False), ("tts", 2, 7, True)]


async def test_asr_is_duplex_revisable_and_deduplicates_finals(monkeypatch):
    usages = []
    interim = asyncio.Event()

    async def charge(kind, usage, *, complete):
        usages.append((kind, usage.audio_seconds, complete))

    async def frames():
        yield AudioFrame(0, bytes(640))
        await interim.wait()
        yield AudioFrame(1, bytes(640))

    async def provider(ws):
        task, data = await start(ws, "asr")
        assert data["model"] == ba.ASR_MODEL and data["function"] == "recognition"
        assert data["parameters"]["sample_rate"] == 16000
        assert await ws.recv() == bytes(640)

        async def send(**sentence):
            await emit(
                ws, task, "result-generated", output={"sentence": sentence}, usage={"duration": 1}
            )

        await send(heartbeat=True)
        await send(sentence_id=1, sentence_end=False, text="明天")
        assert await ws.recv() == bytes(640)
        assert await read(ws, "finish-task") == (task, {"input": {}})
        await send(sentence_id=1, sentence_end=True, text="明天下午", begin_time=0, end_time=800)
        await send(sentence_id=1, sentence_end=True, text="重复")
        await send(sentence_id=2, sentence_end=True, text="还是后天")
        await emit(ws, task, "task-finished", usage={"duration": 2})

    async with asyncio.timeout(5), serve(provider, "127.0.0.1", 0) as server:
        loopback(monkeypatch, server)
        service = audio(usage=charge)
        events = []
        async for item in service.recognize_stream(
            frames(), StreamingAsrOptions(ba.ASR_MODEL, SPEC), call=CALL
        ):
            events.append(item)
            interim.set()
        assert [(i.text, i.is_final) for i in events] == [
            ("明天", False),
            ("明天下午", True),
            ("还是后天", True),
        ]
        assert events[0].utterance_id == events[1].utterance_id != events[2].utterance_id
        assert events[0].revision < events[1].revision
        assert events[1].begin_ms == 0 and events[1].end_ms == 800
        assert usages == [("asr", 2, True)]


async def test_upstream_diagnostics_are_not_reflected(monkeypatch):
    async def provider(ws):
        task, _ = await read(ws, "run-task")
        await ws.send(
            json.dumps(
                {
                    "header": {
                        "task_id": task,
                        "event": "task-failed",
                        "error_code": "Unauthorized",
                        "error_message": "secret",
                    }
                }
            )
        )

    async with asyncio.timeout(5), serve(provider, "127.0.0.1", 0) as server:
        loopback(monkeypatch, server)
        with pytest.raises(SpeechError) as exc:
            await anext(audio().synthesize(Phrase("你好"), call=CALL))
        assert exc.value.kind == SpeechErrorKind.authentication
        assert "secret" not in str(exc.value)


async def test_warm_socket_sends_no_task_or_charge_until_a_checked_phrase(monkeypatch):
    connections, submitted, charges, tasks = [], [], [], []

    async def charge(kind, usage, *, complete):
        charges.append((kind, complete))

    async def provider(ws):
        connections.append(ws)
        task, _ = await start(ws, "tts")
        tasks.append(task)
        submitted.append((await read(ws, "continue-task"))[1])
        await read(ws, "finish-task")
        await ws.send(bytes(80))
        await emit(ws, task, "task-finished")

    async with asyncio.timeout(5), serve(provider, "127.0.0.1", 0) as server:
        loopback(monkeypatch, server)
        service = audio(usage=charge)
        await asyncio.gather(service.prepare_synthesis(), service.prepare_synthesis())
        assert len(connections) == 1 and not submitted and not charges
        # A ping barrier proves the server has received all earlier frames.
        pong = await service._tts.ping()
        await pong
        assert not tasks and not submitted
        assert [c.audio async for c in service.synthesize(Phrase("去河边。"), call=CALL)] == [
            bytes(80)
        ]
        await service.close()
    assert len(connections) == 1
    assert submitted == [{"input": {"text": "去河边。"}}] and charges == [("tts", True)]


async def test_interruption_does_not_wait_for_closing_peer(monkeypatch):
    closing, permit_close, retired = asyncio.Event(), asyncio.Event(), asyncio.Event()
    opened = []

    async def provider(ws):
        opened.append(ws)
        first = len(opened) == 1
        task, _ = await start(ws, "tts")
        await read(ws, "continue-task")
        await read(ws, "finish-task")
        await ws.send(b"\1\0" if first else b"\2\0")
        if first:
            await ws.wait_closed()
            retired.set()
        else:
            await emit(ws, task, "task-finished")

    async with asyncio.timeout(6), serve(provider, "127.0.0.1", 0) as server:
        loopback(monkeypatch, server)
        service = audio()
        old = service.synthesize(Phrase("旧话。"), call=CALL)
        assert (await anext(old)).audio == b"\1\0"
        original_close = service._tts.close

        async def delayed_close():
            closing.set()
            await permit_close.wait()
            await original_close()

        monkeypatch.setattr(service._tts, "close", delayed_close)

        async def correct():
            await old.aclose()
            return [c.audio async for c in service.synthesize(Phrase("改口。"), call=CALL)]

        newer = asyncio.create_task(correct())
        try:
            await closing.wait()
            done, _ = await asyncio.wait({newer}, timeout=1)
            assert newer in done, "next utterance was blocked on the retired synthesis socket"
            assert newer.result() == [b"\2\0"]
            assert len(opened) == 2 and not retired.is_set()
        finally:
            permit_close.set()
            await newer
            await service.close()
        await retired.wait()
