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
