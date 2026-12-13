"""A recent QQ exchange can inform a decision without requiring a reply."""

from __future__ import annotations

from collections.abc import Awaitable, Callable
from dataclasses import dataclass

from sqlalchemy import select
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.ext.asyncio import AsyncSession

from ling.infra.models import IdempotencyKey
from ling.infra.security import new_id

# Only retain the expected reply ID while waiting. Re-read both messages at decision time.
FOLLOWING = "after_group_reply:"
_POLL_SOURCE = "group_poll_reply_source"
SourceCheck = Callable[[str], Awaitable[bool]]


async def remember_poll_reply(session: AsyncSession, *, turn_id: str, source_id: str) -> None:
    """Link a confirmed single-target poll reply without changing the original message's turn."""
    await session.execute(insert(IdempotencyKey).values(
        id=new_id("idem"), scope=_POLL_SOURCE, key=turn_id, result_ref=source_id,
    ).on_conflict_do_nothing(index_elements=[IdempotencyKey.scope, IdempotencyKey.key]))


async def poll_reply_source(session: AsyncSession, *, turn_id: str) -> str | None:
    return await session.scalar(select(IdempotencyKey.result_ref).where(
        IdempotencyKey.scope == _POLL_SOURCE, IdempotencyKey.key == turn_id,
    ))


@dataclass(frozen=True)
class GroupExchange:
    reply_id: str
    note: str
