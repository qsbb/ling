"""A trusted call bridge belongs to one accepted attempt. It cannot be supplied as JSON."""

from __future__ import annotations

from collections.abc import Awaitable, Callable, Mapping
from typing import Protocol

from sqlalchemy.ext.asyncio import AsyncSession

from ling.ports.voice_calls import Phrase


class LiveReply(Protocol):
    floor_id: str
    scene: str
    gestures: Mapping[str, str]

    async def attach(self, session: AsyncSession, turn_id: str, attempt: int) -> None: ...
    def generating(self, stop: Callable[[], None], stopped: Callable[[], bool]) -> None: ...
    async def play(
        self,
        phrase: Phrase,
        *,
        guard: Callable[[], Awaitable[None]],
        allowed: bool,
    ) -> str:
        """Return only the contiguous, verified, spoken prefix."""
        ...

    async def settle(self, session: AsyncSession, message_id: str | None) -> None: ...
