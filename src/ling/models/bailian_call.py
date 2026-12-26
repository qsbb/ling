"""Bailian realtime audio, Beijing workspace. File ASR/TTS never uses this adapter.

https://help.aliyun.com/zh/model-studio/qwen-audio-tts-websocket-api
https://help.aliyun.com/zh/model-studio/fun-asr-realtime-websocket-api
"""

from __future__ import annotations

import asyncio
import contextlib
import json
import re
import time
import uuid
from collections.abc import AsyncIterator
from typing import Any

import httpx
from websockets.asyncio.client import ClientConnection, connect
from websockets.exceptions import InvalidStatus, WebSocketException

from ling.ports.speech import (
    AsrEvent,
    AudioFrame,
    SpeechCall,
    SpeechError,
    SpeechErrorKind,
    SpeechUsage,
    StreamingAsrOptions,
    TtsChunk,
)
from ling.ports.voice_calls import CallVoice, Phrase, UsageCollector

TTS_MODEL = "qwen-audio-3.1-tts-flash"
ASR_MODEL = "fun-asr-realtime"
SYSTEM_VOICES = {
    "longanhuan_v3.1": "龙安欢",
    "longanlingxin_v3.1": "龙安灵心",
    "longanfengyue_v3.1": "龙安风悦",
    "xunanchuan_v3.1": "许南川",
}
# The API key must never be forwarded to an arbitrary URL supplied as a voice setting.
_WORKSPACE = re.compile(
    r"https://([a-z0-9][a-z0-9-]{0,61}[a-z0-9])\.cn-beijing\.maas\.aliyuncs\.com(?:/api/v1)?/?"
)


def workspace(base_url: str | None) -> str:
    match = _WORKSPACE.fullmatch((base_url or "").strip().lower())
    if not match:
        raise SpeechError(SpeechErrorKind.invalid_request, "请填写百炼北京工作空间的 HTTPS 地址")
    return match[1]


def _fail(status: int | str = 0) -> SpeechError:
    if status in (401, 403, "InvalidApiKey", "Unauthorized", "AccessDenied"):
        return SpeechError(SpeechErrorKind.authentication, "请检查百炼密钥和工作空间权限")
    if status in (429, "Throttling", "Throttling.RateQuota", "QuotaExceeded"):
        return SpeechError(SpeechErrorKind.rate_limited, "百炼调用受限，请检查额度或稍后重试")
    if status in (400, 404, "InvalidParameter", "InvalidVoice"):
        return SpeechError(SpeechErrorKind.invalid_request, "请核对音色 ID、目标模型和工作空间")
    return SpeechError(SpeechErrorKind.unavailable, "百炼实时语音暂不可用")


@contextlib.asynccontextmanager
async def _provider_errors() -> AsyncIterator[None]:
    try:
        yield
    except InvalidStatus as exc:
        raise _fail(exc.response.status_code) from None
    except (TimeoutError, httpx.TimeoutException):
        raise SpeechError(SpeechErrorKind.timeout, "实时语音服务响应超时") from None
    except (OSError, WebSocketException, httpx.HTTPError):
        raise _fail() from None
    except (KeyError, TypeError, AttributeError, ValueError):
        raise SpeechError(SpeechErrorKind.protocol, "实时语音服务返回了不完整的数据") from None


def _request(task_id: str, action: str, **payload: Any) -> str:
    return json.dumps(
        {
            "header": {"action": action, "task_id": task_id, "streaming": "duplex"},
            "payload": {"input": {}, **payload},
        },
        ensure_ascii=False,
    )


def _event(raw: str, task: str) -> tuple[str, dict[str, Any]]:
    message = json.loads(raw)
    header = message["header"]
    if header["task_id"] != task:
        raise ValueError("unexpected speech task")
    if header["event"] == "task-failed":
        raise _fail(header.get("error_code", ""))
    return header["event"], message["payload"]


def _int(value: Any) -> int | None:
    return value if type(value) is int and value >= 0 else None


class Direct(connect):
    def process_redirect(self, exc: Exception) -> Exception:
        return exc


class BailianAudio:
    def __init__(
        self,
        *,
        provider_id: str,
        base_url: str,
        api_key: str,
        voice: CallVoice,
        timeout_seconds: float = 30,
        silence_ms: int = 500,
        usage: UsageCollector | None = None,
    ) -> None:
        self.provider_id = provider_id
        self.host = f"{workspace(base_url)}.cn-beijing.maas.aliyuncs.com"
        self._key = api_key
        self._voice = voice
        self._timeout = timeout_seconds
        self._silence = silence_ms
        self._usage = usage
        self._tts: ClientConnection | None = None
        self._retiring: set[asyncio.Task[None]] = set()
        self._idle_since = 0.0
        self._output_lock = asyncio.Lock()

    async def verify(self) -> str:
        """Returns a vendor revision token only. Never persist enrollment samples/prompts."""
        if self._voice.source_kind == "system":
            if self._voice.voice_id not in SYSTEM_VOICES:
                raise SpeechError(SpeechErrorKind.invalid_request, "请选择已支持的系统声线")
            return TTS_MODEL
        async with _provider_errors(), httpx.AsyncClient(timeout=self._timeout) as client:
            response = await client.post(
                f"https://{self.host}/api/v1/services/audio/tts/customization",
                headers={"Authorization": f"Bearer {self._key}"},
                json={
                    "model": "voice-enrollment",
                    "input": {
                        "action": "query_voice",
                        "voice_id": self._voice.voice_id,
                    },
                },
            )
            if response.status_code != 200:
                raise _fail(response.status_code)
            details = response.json()["output"]
            if details["voice_id"] != self._voice.voice_id or details["target_model"] != TTS_MODEL:
                raise _fail(400)
            if details.get("status") == "DEPLOYING":
                raise SpeechError(SpeechErrorKind.unavailable, "声线仍在部署，请稍后重试")
            if details.get("status") != "OK":
                raise SpeechError(SpeechErrorKind.unavailable, "这副声线已停用或不可用")
            revision = details.get("gmt_modified")
            if not isinstance(revision, str) or not 0 < len(revision) <= 100:
                raise ValueError("voice revision unavailable")
            return revision

    async def _open(self) -> ClientConnection:
        return await Direct(
            f"wss://{self.host}/api-ws/v1/inference",
            additional_headers={"Authorization": f"Bearer {self._key}"},
            open_timeout=self._timeout,
            close_timeout=1,
            compression=None,
        )

    async def _start(self, ws: ClientConnection, task_id: str, **params: Any) -> None:
        await ws.send(_request(task_id, "run-task", task_group="audio", **params))
        first = await asyncio.wait_for(ws.recv(), timeout=self._timeout)
        if not isinstance(first, str) or _event(first, task_id)[0] != "task-started":
            raise ValueError("task not started")

    def _retire_synthesis(self) -> None:
        # A full receive buffer can delay the close handshake until close_timeout.
        # Detach first. A correction must never wait for, or read from, this socket.
        ws, self._tts = self._tts, None
        if ws is None:
            return

        async def finish(old: ClientConnection) -> None:
            with contextlib.suppress(OSError, TimeoutError, WebSocketException):
                await old.close()

        retiring = asyncio.create_task(finish(ws))
        self._retiring.add(retiring)
        retiring.add_done_callback(self._retiring.discard)

    async def close(self) -> None:
        self._retire_synthesis()
        if self._retiring:
            await asyncio.gather(*self._retiring)

    async def _synthesis_socket(self) -> ClientConnection:
        if self._tts and (
            self._tts.close_code is not None or time.monotonic() - self._idle_since >= 55
        ):
            self._retire_synthesis()
        if self._tts is None:
            self._tts = await self._open()
            self._idle_since = time.monotonic()
        return self._tts

    async def prepare_synthesis(self) -> None:
        # A warm connection shares the same lock as a real task. A concurrent
        # first phrase can reuse it. Nothing on this path submits a voice or text.
        async with self._output_lock, _provider_errors():
            await self._synthesis_socket()

    async def synthesize(self, phrase: Phrase, *, call: SpeechCall) -> AsyncIterator[TtsChunk]:
        """One short phrase per duplex task, reusing the connection only after a clean EOF.

        A task boundary remains unambiguous even for voices without word timestamps.
        Cancellation closes the old transport, including when finish-task is already in flight.
        """
        if not phrase.text.strip():
            raise _fail(400)
        # The vendor parses bracket effects even in PlainText. Quoted/user text is data.
        text = phrase.text.replace("[", "［").replace("]", "］")
        if phrase.effect in ("giggles", "sighing"):
            text = f"[{phrase.effect}]{text}"
        settings: dict[str, Any] = {
            "voice": self._voice.voice_id,
            "text_type": "PlainText",
            "format": "pcm",
            "sample_rate": 24000,
        }
        if phrase.instruction:
            settings["instruction"] = phrase.instruction
        async with self._output_lock, _provider_errors():
            task = str(uuid.uuid4())
            ws = await self._synthesis_socket()
            clean = False
            usage = SpeechUsage()
            size = seq = 0
            try:
                await self._start(
                    ws,
                    task,
                    task="tts",
                    function="SpeechSynthesizer",
                    model=TTS_MODEL,
                    parameters=settings,
                )
                await ws.send(_request(task, "continue-task", input={"text": text}))
                await ws.send(_request(task, "finish-task"))
                while True:
                    message = await asyncio.wait_for(ws.recv(), timeout=self._timeout)
                    if isinstance(message, bytes):
                        if message:
                            size += len(message)
                            yield TtsChunk(seq, message)
                            seq += 1
                        continue
                    event, payload = _event(message, task)
                    reported = payload.get("usage") or {}
                    inputs = _int(reported.get("input_tokens"))
                    outputs = _int(reported.get("output_tokens"))
                    if inputs is not None and outputs is not None:
                        usage = SpeechUsage(
                            input_tokens=inputs,
                            output_tokens=outputs,
                            unit_kind="tokens",
                            usage_source="provider",
                        )
                    if event == "task-finished":
                        if not size or size % 2:
                            raise SpeechError(SpeechErrorKind.invalid_audio, "上游未返回完整语音")
                        self._idle_since = time.monotonic()
                        clean = True
                        return
                    if event != "result-generated":
                        raise ValueError("unexpected synthesis event")
            finally:
                if not clean:
                    self._retire_synthesis()
                if self._usage:
                    await self._usage("tts", usage, complete=clean)

    async def recognize_stream(
        self,
        frames: AsyncIterator[AudioFrame],
        options: StreamingAsrOptions,
        *,
        call: SpeechCall,
    ) -> AsyncIterator[AsrEvent]:
        if (
            options.model_id,
            options.spec.sample_rate_hz,
            options.spec.channels,
            options.spec.codec,
        ) != (ASR_MODEL, 16000, 1, "pcm_s16le") or not 200 <= self._silence <= 6000:
            raise _fail(400)
        task = str(uuid.uuid4())
        usage = SpeechUsage()
        finished = False
        async with _provider_errors():
            ws = await self._open()
            sender: asyncio.Task[None] | None = None
            try:
                await self._start(
                    ws,
                    task,
                    task="asr",
                    function="recognition",
                    model=ASR_MODEL,
                    parameters={
                        "format": "pcm",
                        "sample_rate": 16000,
                        "max_sentence_silence": self._silence,
                        "heartbeat": True,
                    },
                )

                async def send_frames() -> None:
                    try:
                        async for frame in frames:
                            await ws.send(frame.data)
                        await ws.send(_request(task, "finish-task"))
                    except Exception:
                        await ws.close()
                        raise

                sender = asyncio.create_task(send_frames())
                final = -1
                revision = 0
                while True:
                    raw = await asyncio.wait_for(ws.recv(), timeout=self._timeout)
                    if not isinstance(raw, str):
                        raise ValueError("unexpected ASR binary")
                    event, payload = _event(raw, task)
                    duration = _int((payload.get("usage") or {}).get("duration"))
                    if duration is not None:
                        usage = SpeechUsage(
                            audio_seconds=duration,
                            unit_kind="audio_seconds",
                            usage_source="provider",
                        )
                    if event == "task-finished":
                        finished = True
                        return
                    if event != "result-generated":
                        raise ValueError("unexpected recognition event")
                    sentence = payload["output"]["sentence"]
                    if sentence.get("heartbeat"):
                        continue
                    number = _int(sentence.get("sentence_id"))
                    end = sentence["sentence_end"]
                    if (
                        number is None
                        or type(end) is not bool
                        or not isinstance(sentence["text"], str)
                    ):
                        raise ValueError("invalid speech result")
                    if number <= final:
                        continue
                    revision += 1
                    if end:
                        final = number
                    yield AsrEvent(
                        f"{task}:{number}",
                        revision,
                        sentence["text"],
                        end,
                        begin_ms=_int(sentence.get("begin_time")),
                        end_ms=_int(sentence.get("end_time")),
                    )
            finally:
                if sender:
                    sender.cancel()
                    await asyncio.gather(sender, return_exceptions=True)
                await ws.close()
                if self._usage:
                    await self._usage("asr", usage, complete=finished)
