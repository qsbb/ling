"""Non-blocking, bounded console event projection shared by API and worker."""

from __future__ import annotations

import asyncio
import logging
from collections import deque
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager, suppress
from datetime import UTC, datetime
from typing import Any

from sqlalchemy import delete, insert, select, text

from ling.infra.db import independent_session_scope
from ling.infra.models import ConsoleEvent
from ling.logging_setup import ContextFilter, _entry_from_record

RETENTION = 20000
BATCH = 256


class ArchiveHandler(logging.Handler):
    def __init__(self, process: str) -> None:
        super().__init__(logging.INFO)
        self.process = process
        self.queue: deque[dict[str, Any]] = deque(maxlen=2048)
        self.lost = 0
        self.addFilter(ContextFilter())

    def emit(self, record: logging.LogRecord) -> None:
        if getattr(record, "buffer_exclude", False) or not record.name.startswith("ling."):
            return
        try:
            entry = _entry_from_record(record)
            data = entry.to_dict()
            # Free-form attributes may contain prompt fragments, credentials or objects.
            # Persist only the diagnostic envelope and a small set of numeric measurements.
            data.pop("attributes", None)
            data["message"] = entry.message[:1024].replace("\x00", "")
            data["process"] = self.process
            metrics = {
                k: v
                for k, v in entry.attributes.items()
                if k in {"duration_ms", "elapsed_ms", "status_code", "count"} and type(v) is int
            }
            if metrics:
                data["attributes"] = metrics
            if len(self.queue) == self.queue.maxlen:
                self.lost += 1
            self.queue.append({"levelno": entry.levelno, "payload": data})
        except Exception:
            self.lost += 1

    async def flush_batch(self) -> None:
        self.acquire()
        try:
            batch = [self.queue.popleft() for _ in range(min(BATCH, len(self.queue)))]
            lost, self.lost = self.lost, 0
        finally:
            self.release()
        if not batch and not lost:
            return
        if lost:
            batch.insert(
                0,
                dict(
                    levelno=30,
                    payload=dict(
                        process=self.process,
                        timestamp=datetime.now(UTC).isoformat(),
                        logger="ling.ops.archive",
                        kind="runtime",
                        level="warning",
                        message=f"归档中断，缺少 {lost} 条事件",
                        event_name="archive_gap",
                    ),
                ),
            )
        try:
            async with asyncio.timeout(3), independent_session_scope() as session:
                # Sequence allocation alone would let a later commit hide an earlier one.
                await session.execute(text("SELECT pg_advisory_xact_lock(710238175291)"))
                await session.execute(insert(ConsoleEvent), batch)
                newest = await session.scalar(
                    select(ConsoleEvent.cursor).order_by(ConsoleEvent.cursor.desc()).limit(1)
                )
                if newest and newest > RETENTION:
                    await session.execute(
                        delete(ConsoleEvent).where(ConsoleEvent.cursor <= newest - RETENTION)
                    )
        except Exception:
            self.acquire()
            try:
                self.lost += len(batch) + max(0, lost - 1)
            finally:
                self.release()


@asynccontextmanager
async def archive_events(process: str) -> AsyncIterator[None]:
    handler = ArchiveHandler(process)
    root = logging.getLogger()
    root.addHandler(handler)
    stop = asyncio.Event()

    async def write() -> None:
        while not stop.is_set():
            with suppress(TimeoutError):
                await asyncio.wait_for(stop.wait(), timeout=1)
            await handler.flush_batch()

    task = asyncio.create_task(write(), name="console-archive")
    try:
        yield
    finally:
        root.removeHandler(handler)
        stop.set()
        await task
        while handler.queue:
            await handler.flush_batch()
