"""登记顺序由连接保证。群消息持久化后，生成可以与后续登记重叠。"""

from __future__ import annotations

import asyncio
from collections.abc import AsyncIterable, Awaitable, Callable
from contextvars import ContextVar

_registered: ContextVar[asyncio.Event | None] = ContextVar("group_registered", default=None)
# Limit outstanding frame handlers per connection, independent of speaking limits.
_MAX_IN_FLIGHT = 8


def group_registered() -> None:
    ready = _registered.get()
    if ready is not None:
        ready.set()


async def receive_in_order(
    events: AsyncIterable[str | bytes], handle: Callable[[str | bytes], Awaitable[object]],
) -> None:
    async def run(raw: str | bytes, ready: asyncio.Event) -> None:
        token = _registered.set(ready)
        try:
            await handle(raw)
        finally:
            _registered.reset(token)
            ready.set()

    active: set[asyncio.Task[None]] = set()
    async with asyncio.TaskGroup() as tasks:
        async for raw in events:
            while len(active) >= _MAX_IN_FLIGHT:
                _, remaining = await asyncio.wait(active, return_when=asyncio.FIRST_COMPLETED)
                active.intersection_update(remaining)
            ready = asyncio.Event()
            task = tasks.create_task(run(raw, ready))
            active.add(task)
            task.add_done_callback(active.discard)
            # A failed, ignored or private frame only signals on completion.
            await ready.wait()



async def inputs_current(session, window_id: str, *, through: int, admitted: tuple[str, ...], browse) -> bool:
    """Check the current room at first emission. Never use a different audience to refresh."""
    from sqlalchemy import func, select

    from ling.domains.conversation.service import visible_to_model
    from ling.infra.models import Message
    from ling.infra.platform_messages import group_input_after
    from ling.settings.connector_overrides import visible_group_sender

    if browse is not None and getattr(browse, "participation", None) and not browse.preselected:
        return await browse.group_inputs_current()
    # The text-only and focused selectors can see a narrower set of messages.
    # Do not append the full QQ page to their public expression step.
    if not through and admitted:
        through = await session.scalar(select(func.max(Message.sequence)).where(
            Message.window_id == window_id, Message.id.in_(admitted),
        )) or 0
    if not through:
        return not admitted
    return not await session.scalar(select(Message.id).where(
        Message.window_id == window_id, Message.role == "user", Message.state == "completed",
        group_input_after(through), Message.id.not_in(admitted),
        Message.retracted_at.is_(None), Message.recalled_at.is_(None), visible_to_model(),
        await visible_group_sender(session, window_id),
    ).limit(1))
