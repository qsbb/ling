"""The media connection owns the audio transport, never a database session."""

from __future__ import annotations

import asyncio
import contextlib
import logging
from collections.abc import Coroutine
from typing import TYPE_CHECKING, Any

from fastapi import WebSocket, WebSocketDisconnect
from pydantic import ValidationError

from ling.api.errors import LingError
from ling.contracts.voice_calls import (
    DOWN_HZ,
    MAX_CONTROL_BYTES,
    PROTOCOL,
    UP_HZ,
    Bind,
    ClientError,
    Control,
    ControlFrame,
    Hangup,
    Hold,
    Interrupt,
    Kind,
    Playback,
    Ready,
)
from ling.domains.conversation.service import TurnAttemptChanged
from ling.infra.db import session_scope
from ling.infra.voice_calls import VoiceCall
from ling.kernel.call_delivery import Played
from ling.kernel.mcp_execution import digest
from ling.kernel.turn_settlement import TurnSourceChanged
from ling.ports.speech import SpeechCall, SpeechError, SpeechErrorKind, SpeechUsage
from ling.ports.voice_calls import CallAudio, Phrase
from ling.universal.service import Rejected
from ling.voice_calls import evidence
from ling.voice_calls.access import Target
from ling.voice_calls.playback import Output
from ling.voice_calls.recovery import expire_call
from ling.voice_calls.tickets import LIVE_TTL, bind, renew

if TYPE_CHECKING:
    from ling.voice_calls.listening import Microphone

log = logging.getLogger(__name__)
PREVIEWS = {
    "warm": [
        Phrase("你来啦。", "熟悉的人刚接通电话，放松一点，带着笑意。"),
        Phrase("今天过得怎么样？", "自然地问，稍微放慢。"),
    ],
    "quiet": [Phrase("我在听呢，慢慢说。", "轻声、平静，像在安静的房间里。")],
    "long": [
        Phrase("我刚刚走到那家书店门口。"),
        Phrase("雨停了，树叶上还有水。"),
        Phrase("你听，屋檐还在滴答响。", "轻一点，带着一点好奇。"),
    ],
}


class ProtocolError(ValueError):
    pass


async def receive(ws: WebSocket) -> str | bytes:
    message = await ws.receive()
    if message["type"] == "websocket.disconnect":
        raise WebSocketDisconnect()
    if (raw := message.get("text")) is not None:
        if len(raw.encode()) > MAX_CONTROL_BYTES:
            raise ProtocolError("invalid_frame")
        return str(raw)
    if (data := message.get("bytes")) is None:
        raise ProtocolError("invalid_frame")
    return bytes(data)


async def first(ws: WebSocket) -> str:
    item = await asyncio.wait_for(receive(ws), 10)
    if not isinstance(item, str):
        raise ProtocolError("invalid_frame")
    return item


def live_sessions(ws: WebSocket) -> dict[str, Media]:
    return ws.app.state.voice_calls


class Media:
    def __init__(self, ws: WebSocket, row: VoiceCall, target: Target) -> None:
        self.ws = ws
        self.call = row
        self.target = target
        self.state = ws.app.state
        self.audio: CallAudio = target.access.audio(self.usage)
        self.connected = False
        self._send_lock = asyncio.Lock()
        self._seen: dict[str, str] = {}
        self._output_counter = 0
        self.current: Output | None = None
        self.closing = asyncio.Event()
        self.reason = ""
        self._tasks: set[asyncio.Task[None]] = set()
        self._disconnected = False
        self._warming: asyncio.Task[None] | None = None

    def prepare_synthesis(self) -> None:
        """Overlap the transport handshake with ASR setup or role inference."""
        if self.closing.is_set() or (self._warming and not self._warming.done()):
            return

        async def prepare() -> None:
            # A speculative handshake has no chargeable task and no user-facing result.
            with contextlib.suppress(SpeechError):
                await self.audio.prepare_synthesis()

        self._warming = self.fork(prepare())

    async def usage(self, operation: str, usage: SpeechUsage, *, complete: bool) -> None:
        await evidence.record_usage(
            self.call.id,
            self.audio.provider_id,
            self.state.quota,
            operation,
            usage,
            complete=complete,
        )

    def terminate(self, reason: str) -> None:
        if self.closing.is_set():
            return
        self.reason = reason
        self.closing.set()
        if self.current:
            self.current.seal("unknown")
        self.halt_input()

    def halt_input(self) -> None:
        """The preview path has no microphone."""

    async def send(self, event_type: str, /, **fields: Any) -> None:
        async with self._send_lock:
            if self._disconnected or (
                self.closing.is_set()
                and event_type not in ("settled", "ended", "cancel", "error", "cue.cancel")
            ):
                return
            message = {"type": event_type, **{k: v for k, v in fields.items() if v is not None}}
            if event_type in ("connected", "mic.state"):
                message.setdefault("mic_id", None)
            await asyncio.wait_for(self.ws.send_json(message), timeout=2)

    async def frame(self, data: bytes) -> None:
        async with self._send_lock:
            if self.closing.is_set() or not self.current or not self.current.active:
                raise asyncio.CancelledError()
            await asyncio.wait_for(self.ws.send_bytes(data), timeout=2)

    async def check(self, output: Output) -> None:
        if not self.connected or self.closing.is_set() or output is not self.current:
            raise ProtocolError("inactive_output")
        if output.verify_attempt:
            await output.verify_attempt()
        await renew(self.ws, self.call.id)
        provider = self.target.access.provider
        limit = provider.daily_limit_effective()
        if limit and await self.state.quota.used(provider.provider_id) >= limit:
            raise SpeechError(SpeechErrorKind.rate_limited, "此通话供应商今日额度已用完")

    async def checkpoint(self, output: Output) -> None:
        await evidence.checkpoint(self.state.secret_box, self.call.id, output, self.target)

    async def cue(self, output: Output, action: str, start: int, *, silent: bool = False) -> None:
        """Only an authorized live endpoint can supply gesture options."""

    async def open_output(
        self, kind: Kind, *, input_id: str | None = None, listen_id: str | None = None
    ) -> Output:
        if self.current or self.closing.is_set() or not self.connected:
            raise ProtocolError("inactive_output")
        self._output_counter += 1
        output = Output(
            self._output_counter,
            kind,
            input_id=input_id,
            listen_id=listen_id,
            captions=self.call.captions,
        )
        self.current = output
        await evidence.begin(self.call.id, output)
        await self.send(
            "output.open", output_id=output.id, kind=kind, input_id=input_id, listen_id=listen_id
        )
        return output

    def speech_call(self, out: Output | None = None, *, mic: int | None = None) -> SpeechCall:
        return SpeechCall(
            f"{self.call.id}:{out.id if out else 'mic'}",
            str(out.attempt if out else mic),
            self.call.window_id or "preview",
            out.turn_id if out else None,
            self.call.config_revision,
        )

    async def render(self, output: Output, phrases: list[Phrase]) -> Played:
        try:
            result = await output.render(self, self.audio, self.speech_call(output), phrases)
        except (TurnSourceChanged, TurnAttemptChanged):
            await output.stop(self, "source_changed")
            result = output.result()
        if result.confirmed_until:
            await self.checkpoint(output)
        return result

    async def close_output(self, output: Output) -> None:
        if self.current is not output:
            return
        if output.state is None:
            output.seal("unknown" if self.closing.is_set() else "failed")
        async with session_scope() as db:
            await evidence.settle(db, self.call.id, output)
        self.current = None
        output.timing.emit(
            device=self.call.endpoint is not None,
            kind=output.kind,
            state=output.result().state,
            turn_id=output.turn_id,
        )
        await self.send(
            "settled", output_id=output.id, state=output.state, confirmed_until=output.confirmed
        )

    def fork(self, run: Coroutine[Any, Any, None]) -> asyncio.Task[None]:
        task = asyncio.create_task(self._monitored(run))
        self._tasks.add(task)
        task.add_done_callback(self._tasks.discard)
        return task

    async def _monitored(self, run: Coroutine[Any, Any, None]) -> None:
        try:
            await run
        except (WebSocketDisconnect, OSError):
            self._disconnected = True
            self.terminate("disconnected")
        except (
            SpeechError,
            Rejected,
            LingError,
            ValidationError,
            TimeoutError,
            ProtocolError,
        ) as exc:
            if isinstance(exc, SpeechError):
                reason = "voice_unavailable"
            elif isinstance(exc, (Rejected, LingError)):
                reason = "revoked"
            elif isinstance(exc, TimeoutError):
                reason = "timeout"
            elif isinstance(exc, ProtocolError):
                reason = str(exc)
            else:
                reason = "invalid_frame"
            self.terminate(reason)
        except Exception as exc:
            log.warning("voice call operation failed (%s)", type(exc).__name__)
            self.terminate("call_failed")

    def _replay(self, event: Control) -> bool:
        event_id = getattr(event, "event_id", None)
        if not event_id:
            return False
        signature = digest(event.model_dump())
        previous = self._seen.get(event_id)
        if previous and previous != signature:
            raise ProtocolError("event_conflict")
        self._seen[event_id] = signature
        return bool(previous)

    async def _read(self) -> None:
        while not self.closing.is_set():
            raw = await receive(self.ws)
            if isinstance(raw, bytes):
                if not self.connected or not self.call.mic:
                    raise ProtocolError("input_forbidden")
                await self.uplink(raw)
                continue
            event = ControlFrame.model_validate_json(raw).root
            if self._replay(event):
                continue
            if isinstance(event, Hangup):
                current = self.current
                if current and event.output_id == current.id and event.played_until is not None:
                    current.receipt(
                        Interrupt(
                            type="interrupt",
                            output_id=current.id,
                            event_id=event.event_id,
                            reason="hangup",
                            played_until=event.played_until,
                        )
                    )
                self.terminate("hangup")
                return
            if isinstance(event, ClientError) and event.scope == "call":
                self.terminate("device_unavailable")
                return
            if not self.connected:
                raise ProtocolError("not_connected")
            if isinstance(event, (Playback, Interrupt, Hold)):
                out = self.current
                if not out or out.id != event.output_id or out.state:
                    continue
                if isinstance(event, Hold) and not self.call.mic:
                    raise ProtocolError("input_forbidden")
                if not out.receipt(event):
                    await self.send(
                        "error",
                        scope="output",
                        output_id=out.id,
                        code="invalid_cursor",
                        retryable=False,
                    )
                    continue
                if out.confirmed > out.persisted:
                    await self.checkpoint(out)
                if isinstance(event, Hold):
                    await self.held(out, event)
                continue
            if isinstance(event, ClientError) and event.scope == "output":
                if self.current and event.output_id == self.current.id:
                    self.current.seal("failed")
                continue
            await self.control(event)

    async def held(self, output: Output, hold: Hold) -> None:
        raise ProtocolError("input_forbidden")

    async def uplink(self, raw: bytes) -> None:
        raise ProtocolError("input_forbidden")

    async def control(self, event: Control) -> None:
        raise ProtocolError("input_forbidden")

    async def renewed(self) -> None:
        """A live endpoint may have pending actions to revalidate."""

    async def _watch(self) -> None:
        # Re-authorization and UI liveness have different costs. Renew the
        # client's local timer only after the database checks actually pass.
        clock = asyncio.get_running_loop()
        notify_at = clock.time() + LIVE_TTL.total_seconds() / 3
        while not self.closing.is_set():
            await asyncio.sleep(1)
            if self.closing.is_set():
                return
            async with asyncio.timeout(5):
                await renew(self.ws, self.call.id)
                await self.renewed()
                if clock.time() >= notify_at:
                    await self.send("grant", ttl_ms=int(LIVE_TTL.total_seconds() * 1000))
                    notify_at = clock.time() + LIVE_TTL.total_seconds() / 3
                out = self.current
                if out and out.active and out.verify_attempt:
                    try:
                        await out.verify_attempt()
                    except (TurnSourceChanged, TurnAttemptChanged):
                        if out.active:
                            self.fork(out.stop(self, "source_changed"))

    async def connect(self, mic: Microphone | None) -> bool:
        if self.closing.is_set():
            return False
        await renew(self.ws, self.call.id, connecting=True)
        if self.closing.is_set():
            return False
        # Recognition may have failed while the final admission check was in flight.
        mic_id = mic.id if mic and not mic.stopped else None
        self.connected = True
        await self.send("connected", mic_id=mic_id)
        return mic_id is not None

    async def _prepare(self, ready: Ready) -> None:
        if await self.audio.verify() != self.target.access.version.verified_revision:
            self.terminate("voice_changed")
            return
        if not self.closing.is_set():
            await self.begin(ready)

    async def begin(self, ready: Ready) -> None:
        if self.call.purpose != "preview" or ready.resources:
            raise ProtocolError("invalid_purpose")
        await self.connect(None)
        if self.closing.is_set():
            return
        output = await self.open_output("preview")
        played = await self.render(output, PREVIEWS[self.call.sample or "warm"])
        await self.close_output(output)
        self.terminate(played.state)

    async def serve(self) -> None:
        await self.send(
            "bound",
            protocol=PROTOCOL,
            purpose=self.call.purpose,
            up_hz=UP_HZ,
            down_hz=DOWN_HZ,
            grant_until=self.call.expires_at.isoformat(),
            ttl_ms=int(LIVE_TTL.total_seconds() * 1000),
            mic_window=UP_HZ if self.call.mic else None,
            captions=self.call.captions,
            capture=self.call.mic,
        )
        ready = Ready.model_validate_json(await first(self.ws))
        if not ready.playback or ready.capture != self.call.mic:
            raise ProtocolError("device_unavailable")
        self.fork(self._read())
        self.fork(self._watch())
        self.fork(self._prepare(ready))
        await self.closing.wait()

    async def drain(self) -> None:
        """Live calls additionally wait for an accepted turn to settle."""

    async def finish(self) -> None:
        self.terminate("disconnected")
        try:
            await self.drain()
        finally:
            tasks = tuple(self._tasks)
            for task in tasks:
                task.cancel()
            await asyncio.gather(*tasks, return_exceptions=True)
            with contextlib.suppress(OSError, TimeoutError):
                await self.audio.close()
            if self.current:
                with contextlib.suppress(WebSocketDisconnect, OSError, RuntimeError, TimeoutError):
                    await self.close_output(self.current)
            async with session_scope() as db:
                row = await db.get(VoiceCall, self.call.id, with_for_update=True)
                if row:
                    await expire_call(db, row, self.reason, self.state.secret_box)
            await self.send("ended", reason=self.reason)


async def run_socket(ws: WebSocket, live: type[Media]) -> None:
    if ws.query_params:
        await ws.close(code=1008)
        return
    await ws.accept()
    media = None
    try:
        try:
            message = Bind.model_validate_json(await first(ws))
            row, target = await bind(ws, message)
        except (LingError, Rejected, SpeechError, ValidationError, ProtocolError, TimeoutError):
            await ws.send_json({"type": "ended", "reason": "invalid_ticket"})
            return
        media = (Media if row.purpose == "preview" else live)(ws, row, target)
        live_sessions(ws)[row.id] = media
        await media._monitored(media.serve())
    except (WebSocketDisconnect, OSError):
        if media:
            media.terminate("disconnected")
    finally:
        if media:
            live_sessions(ws).pop(media.call.id, None)
            with contextlib.suppress(WebSocketDisconnect, OSError, TimeoutError):
                await media.finish()
        with contextlib.suppress(RuntimeError, WebSocketDisconnect, OSError):
            await ws.close()
