"""In-process speech and playback ports. No provider credentials cross the call socket."""

from __future__ import annotations

from collections.abc import AsyncIterator
from dataclasses import dataclass, field
from typing import Literal, Protocol

from ling.ports.speech import SpeechCall, SpeechUsage, StreamingAsrProvider, TtsChunk


@dataclass(frozen=True)
class CallVoice:
    voice_id: str = field(repr=False)
    source_kind: Literal["clone", "design", "system"]


@dataclass(frozen=True)
class Phrase:
    """Independently speakable and independently accountable unit."""

    text: str
    instruction: str = ""
    effect: Literal["", "giggles", "sighing"] = ""
    action: str = ""


class CallAudio(StreamingAsrProvider, Protocol):
    """Per-call transport. One concurrent listener and at most one speaking task."""

    async def verify(self) -> str: ...

    async def prepare_synthesis(self) -> None:
        """Optional transport setup only. Never send text or start a billed speech task."""
        ...

    def synthesize(self, phrase: Phrase, *, call: SpeechCall) -> AsyncIterator[TtsChunk]: ...

    async def close(self) -> None: ...


class UsageCollector(Protocol):
    async def __call__(self, operation: str, usage: SpeechUsage, *, complete: bool) -> None: ...
