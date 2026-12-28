"""One authorized microphone epoch and short-lived observations from its PCM clock."""

from __future__ import annotations

import asyncio
import math
import statistics
import sys
from array import array
from collections import deque
from collections.abc import AsyncIterator, Awaitable, Callable
from dataclasses import dataclass

from ling.contracts.voice_calls import FRAME_MS, MIC_SAMPLES, UP_HZ, AudioCursor, AudioPacket
from ling.models.bailian_call import ASR_MODEL
from ling.ports.speech import (
    AsrEvent,
    AudioFrame,
    AudioSpec,
    SpeechCall,
    SpeechError,
    StreamingAsrOptions,
    StreamingAsrProvider,
)

OPTIONS = StreamingAsrOptions(ASR_MODEL, AudioSpec("audio/pcm", "raw", "pcm_s16le", UP_HZ, 1))
WINDOW_SAMPLES = 2 * MIC_SAMPLES
# Keep observations, not the original audio. No pitch claim on weak/aperiodic sound.
HISTORY_MS = 90_000
QUEUE_PACKETS = 1_000 // FRAME_MS


def _pitch(samples: array[int]) -> float | None:
    """Approximate fundamental frequency. Average to 4 kHz and compare equal-length windows."""
    values = [sum(samples[i : i + 4]) for i in range(0, len(samples), 4)]
    average = round(statistics.mean(values))
    centered = [item - average for item in values]
    probe = centered[:96]
    energy = math.sumprod(probe, probe)
    if not energy:
        return None
    scores = []
    for shift in range(8, 62):
        other = centered[shift : shift + len(probe)]
        divisor = math.sqrt(energy * math.sumprod(other, other))
        scores.append(math.sumprod(probe, other) / divisor if divisor else 0)
    peaks = [
        (i + 8, score)
        for i, score in enumerate(scores)
        if i and i + 1 < len(scores) and scores[i - 1] < score >= scores[i + 1]
    ]
    best = max((value for _, value in peaks), default=0)
    for lag, score in peaks:
        if score >= max(0.78, best * 0.95):
            return UP_HZ / 4 / lag
    return None


@dataclass(frozen=True, slots=True)
class Moment:
    end_ms: int
    level: float
    pitch: float | None
    overlap: bool


class Observations:
    """Local, per-route comparisons only. No speaker profile and no emotion classifier."""

    def __init__(self) -> None:
        self._pcm = bytearray()
        self._windows: deque[Moment] = deque(maxlen=HISTORY_MS // (2 * FRAME_MS))
        self._end = 0
        self._last_end: int | None = None
        self._last_level: float | None = None

    def add(self, pcm: bytes, overlap: bool) -> None:
        self._pcm.extend(pcm)
        size = WINDOW_SAMPLES * 2
        while len(self._pcm) >= size:
            samples = array("h", self._pcm[:size])
            del self._pcm[:size]
            if sys.byteorder != "little":
                samples.byteswap()
            self._end += FRAME_MS * 2
            rms = math.sqrt(math.sumprod(samples, samples) / WINDOW_SAMPLES)
            level = 20 * math.log10(max(1, rms) / 32768)
            pitch = _pitch(samples) if rms > 24 and max(map(abs, samples)) < 32767 else None
            self._windows.append(Moment(self._end, level, pitch, overlap))

    def describe(self, event: AsrEvent) -> str:
        start, end = event.begin_ms, event.end_ms
        if (
            not event.is_final
            or start is None
            or end is None
            or not 0 <= start < end <= self._end + 2 * FRAME_MS
        ):
            return ""
        if self._last_end is not None and start < self._last_end:
            return ""
        hints = []
        if self._last_end is not None:
            hints.append(f"距上句约{start - self._last_end}毫秒")
        self._last_end = end
        length = sum(char.isalnum() for char in event.text)
        if length:
            hints.append(f"约{(end - start) / 1000:.2f}秒内识别到{length}个字母或汉字")
        windows = [w for w in self._windows if start + FRAME_MS * 2 <= w.end_ms <= end]
        if any(w.overlap for w in windows):
            hints.append("双方声音有重叠，可能有回声")
        voiced = [w for w in windows if w.pitch and not w.overlap]
        if len(voiced) >= 6 and len(voiced) * 3 >= len(windows):
            level = statistics.median(w.level for w in voiced)
            if self._last_level is not None:
                hints.append(f"相对上次可比有声段的电平约{level - self._last_level:+.1f}dB")
            self._last_level = level
            third = len(voiced) // 3
            parts = (voiced[:third], voiced[third:-third], voiced[-third:])
            trend = "、".join(
                str(round(statistics.median(w.pitch for w in part if w.pitch))) for part in parts
            )
            hints.append(f"前中后有声段基频粗估为{trend}Hz")
        return "，".join(hints)


class Microphone:
    def __init__(self, stream_id: int) -> None:
        self.id = stream_id
        self.cursor = AudioCursor(stream_id)
        self._frames: asyncio.Queue[AudioFrame | None] = asyncio.Queue(QUEUE_PACKETS)
        self.started = asyncio.Event()
        self.stopped = False
        self._observations = Observations()
        self._last: dict[str, int] = {}

    def put(self, packet: AudioPacket, *, overlap: bool) -> None:
        if self.stopped or not self.cursor.accept(packet):
            return
        self._frames.put_nowait(AudioFrame(packet.seq, packet.pcm))
        self._observations.add(packet.pcm, overlap)

    def stop(self) -> None:
        if self.stopped:
            return
        self.stopped = True
        self._observations = Observations()
        while not self._frames.empty():
            self._frames.get_nowait()
        self._frames.put_nowait(None)
        self.started.set()

    async def _uplink(self) -> AsyncIterator[AudioFrame]:
        # The adapter only pulls audio after its upstream task-started event.
        self.started.set()
        while not self.stopped:
            frame = await self._frames.get()
            if frame is None or self.stopped:
                break
            yield frame

    async def run(
        self,
        provider: StreamingAsrProvider,
        call: SpeechCall,
        heard: Callable[[AsrEvent, str], Awaitable[None]],
        failed: Callable[[], Awaitable[None]],
    ) -> None:
        try:
            async for event in provider.recognize_stream(self._uplink(), OPTIONS, call=call):
                if self.stopped:
                    continue
                previous = self._last.get(event.utterance_id, -1)
                if previous == -2 or event.revision <= previous:
                    continue
                self._last[event.utterance_id] = -2 if event.is_final else event.revision
                await heard(event, self._observations.describe(event))
        except SpeechError:
            pass
        if not self.stopped:
            self.stop()
            await failed()
