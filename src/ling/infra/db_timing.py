"""当前进程两个业务连接池的成功操作计时。不保存 SQL、参数或连接信息。"""

from __future__ import annotations

from collections import deque
from math import ceil
from threading import Lock
from time import perf_counter_ns
from typing import Any

from sqlalchemy import event
from sqlalchemy.ext.asyncio import AsyncEngine
from sqlalchemy.pool import AsyncAdaptedQueuePool, PoolProxiedConnection


class OperationTimes:
    def __init__(self) -> None:
        self._samples: deque[float] = deque(maxlen=200)
        self._lock = Lock()

    def add(self, elapsed_ns: int) -> None:
        with self._lock:
            self._samples.append(elapsed_ns / 1_000_000)

    def summary(self) -> dict[str, Any]:
        with self._lock:
            recent = list(self._samples)
        ordered = sorted(recent)
        n = len(ordered)
        # 与回复耗时页统一使用最近秩。趋势最多 20 组，按时间顺序取组内中位数。
        groups = min(20, n // 2)
        trend = []
        for i in range(groups):
            bucket = sorted(recent[i * n // groups : (i + 1) * n // groups])
            trend.append(round(bucket[(len(bucket) - 1) // 2], 3))
        return {
            "count": n,
            "median_ms": round(ordered[(n - 1) // 2], 3) if n else None,
            "p95_ms": round(ordered[ceil(n * 0.95) - 1], 3) if n else None,
            "trend_ms": trend,
        }


class TimedPool(AsyncAdaptedQueuePool):
    """checkout 事件发生在取到连接之后。包住 connect 才能计入排队、建连和 pre-ping。"""

    acquisition: OperationTimes | None = None

    def connect(self) -> PoolProxiedConnection:
        start = perf_counter_ns()
        connection = super().connect()
        if self.acquisition is not None:
            self.acquisition.add(perf_counter_ns() - start)
        return connection


class DatabaseTiming:
    def __init__(self) -> None:
        self.query = OperationTimes()
        self.acquire = OperationTimes()

    def observe(self, engine: AsyncEngine) -> None:
        pool = engine.sync_engine.pool
        if isinstance(pool, TimedPool):
            pool.acquisition = self.acquire

        # 每条语句用自己的执行上下文，失败的执行不会污染同一连接的下一条语句。
        def before(conn: Any, cursor: Any, statement: Any, params: Any, context: Any, many: bool) -> None:
            context._ling_started_ns = perf_counter_ns()

        def after(conn: Any, cursor: Any, statement: Any, params: Any, context: Any, many: bool) -> None:
            self.query.add(perf_counter_ns() - context._ling_started_ns)

        event.listen(engine.sync_engine, "before_cursor_execute", before)
        event.listen(engine.sync_engine, "after_cursor_execute", after)

    def summary(self) -> dict[str, Any]:
        return {"query": self.query.summary(), "acquire": self.acquire.summary()}
