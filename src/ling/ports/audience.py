"""Read-only audience decision consumed outside the kernel."""

from typing import Protocol

from sqlalchemy.ext.asyncio import AsyncSession


class AudienceView(Protocol):
    @property
    def subject_id(self) -> str: ...

    @property
    def window_id(self) -> str: ...

    @property
    def window_visibility(self) -> str: ...

    @property
    def revision(self) -> int: ...

    def allows_long_term_memory(self) -> bool: ...


class FreezeAudience(Protocol):
    async def __call__(
        self, session: AsyncSession, *, subject_id: str, window_id: str, window_visibility: str,
    ) -> AudienceView: ...
