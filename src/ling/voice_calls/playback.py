"""Separate sent samples, speaker progress and confirmed words on one output."""

from __future__ import annotations

import asyncio
import contextlib
from collections.abc import AsyncGenerator, AsyncIterator, Awaitable, Callable, Sequence
from dataclasses import dataclass
from time import monotonic
from typing import Any, Protocol

from ling.contracts.voice_calls import (
    SPEAKER_SAMPLES,
    AudioPacket,
    EndState,
    Hold,
    Interrupt,
    Kind,
    Playback,
)
from ling.kernel.call_delivery import SpokenContext
from ling.ports.speech import SpeechCall, SpeechError, SpeechErrorKind, TtsChunk
from ling.ports.voice_calls import CallAudio, Phrase
from ling.voice_calls.timing import Timing

# Count samples, since phrase tails and real playback cursors need not be frame aligned.
LEAD_SAMPLES = 20 * SPEAKER_SAMPLES
ACK_TIMEOUT = 5.0
HOLD_TIMEOUT = 15.0
FINAL_CURSOR_TIMEOUT = 2.0


@dataclass(frozen=True, slots=True)
class Played:
    state: EndState
    played_until: int
    confirmed_until: int
    text: str


class Sink(Protocol):
    async def send(self, kind: str, /, **fields: Any) -> None: ...
    async def frame(self, data: bytes) -> None: ...
    async def checkpoint(self, output: Output) -> None: ...
    async def check(self, output: Output) -> None: ...
    async def cue(self, output: Output, action: str, start: int) -> None: ...


class Output:
    """One monotonic stream. A retry gets a distinct output, never another cursor here."""

    def __init__(
        self,
        output_id: int,
        kind: Kind,
        *,
        input_id: str | None = None,
        listen_id: str | None = None,
        captions: bool = False,
    ) -> None:
        self.timing = Timing()
        self.id = output_id
        self.kind = kind
        self.input_id = input_id
        self.listen_id = listen_id
        self.captions = captions
        self.turn_id: str | None = None
        self.attempt: int | None = None
        self.sent = 0
        self.played = 0
        self.confirmed = 0
        self.text = ""
        self.eof = False
        self.hold_id: str | None = None
        self.waiting_for_input = False
        self.stopping = False
        self.state: EndState | None = None
        self._parts: list[tuple[int, str]] = []
        self._next = 0
        self._seq = 0
        self._wake = asyncio.Event()
        self.finished = asyncio.Event()
        self._producer: asyncio.Task[None] | None = None
        self.abort_inference: Callable[[], None] | None = None
        self.verify_attempt: Callable[[], Awaitable[None]] | None = None
        self.persisted = 0
        self.context: SpokenContext | None = None
        self.writing = asyncio.Lock()

    @property
    def active(self) -> bool:
        return not self.stopping and self.state is None

    def _advance(self) -> None:
        while self._next < len(self._parts):
            end, text = self._parts[self._next]
            if end > self.played:
                return
            self.text += text
            self.confirmed = end
            self._next += 1

    def boundary(self, end: int, text: str) -> None:
        if not self.active or end > self.sent or end <= (self._parts[-1][0] if self._parts else 0):
            return
        self._parts.append((end, text))
        self._advance()

    def _position(self, cursor: int) -> bool:
        if self.state is not None or not self.played <= cursor <= self.sent:
            return False
        if self.played != cursor:
            if not self.played:
                self.timing.reported = monotonic()
            self.played = cursor
            self._advance()
            self._wake.set()
        return True

    def receipt(self, event: Playback | Hold | Interrupt) -> bool:
        if event.output_id != self.id or self.state is not None:
            return False
        if isinstance(event, Hold):
            if not self.active or self.hold_id or not self._position(event.played_until):
                return False
            self.hold_id = event.event_id
            self._wake.set()
            return True
        if isinstance(event, Interrupt):
            valid = self._position(event.played_until)
            self.seal("interrupted" if valid else "unknown")
            return valid
        if event.state == "done" and (
            not self.eof
            or event.played_until != self.sent
            or self.hold_id is not None
            or self.stopping
        ):
            return False
        if self.hold_id is not None and event.played_until != self.played:
            return False
        if not self._position(event.played_until):
            return False
        if event.state == "done":
            self.seal("completed" if self.sent else "silent")
        elif event.state == "failed":
            self.seal("failed")
        return True

    def defer_start(self, pending: bool) -> None:
        # A user may continue speaking while the reply is still being prepared.
        # There is no audio at the terminal yet, so a local hold cannot help.
        if self.active and not self.sent and self.kind == "reply":
            self.waiting_for_input = pending
            self._wake.set()

    def resume(self, hold_id: str) -> bool:
        if self.active and self.hold_id == hold_id:
            self.hold_id = None
            self._wake.set()
            return True
        return False

    def freeze(self) -> None:
        """Stop production before requesting a terminal cursor. No new output shares this ID."""
        if self.stopping:
            return
        self.stopping = True
        self._wake.set()
        if self._producer and self._producer is not asyncio.current_task():
            self._producer.cancel()
        if self.abort_inference:
            self.abort_inference()

    def seal(self, state: EndState) -> None:
        if self.state is not None:
            return
        self.state = state
        if state not in ("completed", "silent"):
            self.freeze()
        self.finished.set()
        self._wake.set()

    async def stop(self, sink: Sink, reason: str) -> None:
        if self.active:
            self.freeze()
            await sink.send("cancel", output_id=self.id, hold_id=self.hold_id, reason=reason)
        if self.state is None:
            try:
                await asyncio.wait_for(self.finished.wait(), FINAL_CURSOR_TIMEOUT)
            except TimeoutError:
                self.seal("unknown")

    async def _wait(self) -> None:
        self._wake.clear()
        await asyncio.wait_for(
            self._wake.wait(),
            HOLD_TIMEOUT if self.hold_id or self.waiting_for_input else ACK_TIMEOUT,
        )

    async def _room(self, samples: int = 1) -> bool:
        while self.active and (
            self.hold_id
            or self.waiting_for_input
            or self.sent + samples - self.played > LEAD_SAMPLES
        ):
            await self._wait()
        return self.active

    async def _produce(
        self, sink: Sink, audio: CallAudio, call: SpeechCall, phrases: Sequence[Phrase]
    ) -> None:
        for n, phrase in enumerate(phrases, 1):
            if not await self._room():
                return
            await sink.check(self)
            if not self.active:
                return
            start = self.sent
            part_id = f"p{n}"
            opened = False
            if n == 1:
                self.timing.synthesis = monotonic()
            source = audio.synthesize(phrase, call=call)
            async with contextlib.aclosing(_packets(source)) as packets:
                async for pcm in packets:
                    if not self.sent:
                        self.timing.pcm = monotonic()
                    if not await self._room(len(pcm) // 2):
                        return
                    if not opened:
                        await sink.check(self)
                        if not await self._room(len(pcm) // 2):
                            return
                        await sink.send(
                            "output.part",
                            output_id=self.id,
                            part_id=part_id,
                            start_sample=start,
                            text=phrase.text if self.captions else None,
                        )
                        if self.active and phrase.action:
                            await sink.cue(self, phrase.action, start)
                        opened = True
                    if not await self._room(len(pcm) // 2):
                        return
                    packet = AudioPacket(self.id, self._seq, self.sent, pcm)
                    await sink.frame(packet.encode())
                    if not self.sent:
                        self.timing.sent = monotonic()
                    self.sent += len(pcm) // 2
                    self._seq += 1
            if not self.active:
                return
            if self.sent == start:
                raise SpeechError(SpeechErrorKind.invalid_audio, "未收到音频")
            self.boundary(self.sent, phrase.text)
            await sink.send(
                "output.boundary", output_id=self.id, part_id=part_id, end_sample=self.sent
            )
            if self.confirmed > self.persisted:
                await sink.checkpoint(self)
        if self.active:
            self.eof = True
            await sink.send("output.end", output_id=self.id, total_samples=self.sent)
            if not self.sent:
                self.seal("silent")

    async def render(
        self,
        sink: Sink,
        audio: CallAudio,
        call: SpeechCall,
        phrases: Sequence[Phrase],
    ) -> Played:
        """Run synthesis in a cancellable child, keeping the enclosing turn able to settle."""
        self.abort_inference = None
        if self.active:
            if phrases:
                self.timing.playable = monotonic()
            self._producer = asyncio.create_task(self._produce(sink, audio, call, phrases))
            try:
                await self._producer
                while self.active:
                    await self._wait()
            except asyncio.CancelledError:
                current = asyncio.current_task()
                if self.active or (current and current.cancelling()):
                    self.seal("unknown")
                    raise
            except TimeoutError:
                self.seal("unknown")
                await sink.send("cancel", output_id=self.id, reason="playback_timeout")
            except SpeechError as exc:
                self.seal("failed")
                await sink.send("cancel", output_id=self.id, reason="voice_unavailable")
                await sink.send(
                    "error",
                    scope="output",
                    output_id=self.id,
                    code=exc.kind.value,
                    retryable=exc.retriable,
                )
            finally:
                self._producer = None
        if self.stopping and self.state is None:
            await self.stop(sink, "stopped")
        return self.result()

    def result(self) -> Played:
        if not self.state:
            raise RuntimeError("playback has not settled")
        return Played(self.state, self.played, self.confirmed, self.text)


async def _packets(source: AsyncIterator[TtsChunk]) -> AsyncGenerator[bytes]:
    """Vendor chunks may split samples. Never acknowledge or pad a missing half-sample."""
    pending = b""
    frame_bytes = SPEAKER_SAMPLES * 2
    expected = 0
    try:
        async for chunk in source:
            if chunk.sequence != expected:
                raise SpeechError(SpeechErrorKind.invalid_audio, "上游音频片段不连续")
            expected += 1
            data = pending + chunk.audio
            length = len(data) // frame_bytes * frame_bytes
            for start in range(0, length, frame_bytes):
                yield data[start : start + frame_bytes]
            pending = data[length:]
        if len(pending) % 2:
            raise SpeechError(SpeechErrorKind.invalid_audio, "上游音频样本不完整")
        if pending:
            yield pending
    finally:
        close = getattr(source, "aclose", None)
        if close:
            await close()
