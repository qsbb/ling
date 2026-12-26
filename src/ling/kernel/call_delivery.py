"""A trusted call bridge belongs to one accepted attempt. It cannot be supplied as JSON."""

from __future__ import annotations

from collections.abc import Awaitable, Callable, Mapping
from typing import Protocol

from pydantic import BaseModel, ConfigDict
from sqlalchemy.ext.asyncio import AsyncSession

from ling.ports.voice_calls import Phrase


class SpokenContext(BaseModel):
    """Only references needed to recheck a confirmed utterance. No planned words."""

    model_config = ConfigDict(frozen=True, strict=True, extra="forbid")
    source_ids: tuple[str, ...]
    generation: int | None
    context_sources: tuple[str, ...] = ()
    hidden: bool = False
    literal: bool = False
    model_label: str | None = None


class LiveReply(Protocol):
    floor_id: str
    scene: str
    reconsider_after: int | None
    gestures: Mapping[str, str]

    async def attach(self, session: AsyncSession, turn_id: str, attempt: int) -> None: ...
    def generating(self, stop: Callable[[], None], stopped: Callable[[], bool]) -> None: ...
    async def play(
        self,
        phrase: Phrase,
        *,
        guard: Callable[[], Awaitable[None]],
        allowed: bool,
        context: SpokenContext,
    ) -> str:
        """Return only the contiguous, verified, spoken prefix."""
        ...

    async def settle(self, session: AsyncSession, message_id: str | None) -> None: ...
