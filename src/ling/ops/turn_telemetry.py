"""全链路轮次可观测性：耗时、Token 用量与 Prompt Cache 命中率。

采用同目录临时文件 + ``os.replace`` 原子写入 ``turn_telemetry.json``，
并按环形上限 ``max_entries`` 仅保留最新记录，避免长期运行导致文件无限增长。
"""

from __future__ import annotations

import json
import math
from collections.abc import Mapping
from dataclasses import asdict, dataclass, field, replace
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from ling.infra.json_store import atomic_write_json, lock_json

TURN_TELEMETRY_FILENAME = "turn_telemetry.json"
DEFAULT_MAX_ENTRIES = 200


def compute_cache_hit_ratio(*, prompt_tokens: int, cached_tokens: int) -> float:
    """计算 Prompt Cache 命中率（保留 4 位小数，0 保护并钳制到 [0.0, 1.0]）。"""
    if prompt_tokens <= 0:
        return 0.0
    safe_cached = max(0, min(cached_tokens, prompt_tokens))
    return round(safe_cached / prompt_tokens, 4)


def _ms(value: float | None) -> float | None:
    if value is None or not math.isfinite(float(value)):
        return None
    return round(max(0.0, float(value)), 2)


def _mean(values: list[float | None]) -> float | None:
    measured = [v for v in values if v is not None]
    return round(sum(measured) / len(measured), 2) if measured else None


@dataclass(frozen=True)
class TurnTelemetryRecord:
    """单轮对话的全链路耗时与 Token/缓存观测记录。"""

    turn_id: str
    channel: str
    model_id: str
    recall_ms: float | None
    compile_ms: float | None
    llm_ms: float | None
    delivery_ms: float | None
    total_ms: float | None
    prompt_tokens: int
    completion_tokens: int
    cached_tokens: int
    cache_hit_ratio: float
    memory_hits: int
    proactive_blocked_reason: str | None = None
    created_at: str = field(default_factory=lambda: datetime.now(UTC).isoformat())
    static_prefix_hash: str = ""
    ttft_ms: float | None = None
    light_turn: bool = False
    budget_overruns: bool = False

    timing_version: int = 2
    attempt: int = 1
    floor_wait_ms: float | None = None
    first_delivery_ms: float | None = None
    reply_wait_ms: float | None = None
    last_delivery_ms: float | None = None
    first_delta_ms: float | None = None
    consumer_ms: float | None = None
    accounting_ms: float | None = None
    recall_status: str = "unknown"
    delivery_status: str = "unknown"
    parts_sent: int | None = None
    parts_total: int | None = None

    @property
    def total_latency_ms(self) -> float | None:
        return self.total_ms

    def to_dict(self) -> dict[str, Any]:
        return {**asdict(self), "total_latency_ms": self.total_latency_ms}

    @classmethod
    def from_dict(cls, data: Mapping[str, Any]) -> TurnTelemetryRecord:
        prompt_tokens = max(0, int(data.get("prompt_tokens", 0) or 0))
        completion_tokens = max(0, int(data.get("completion_tokens", 0) or 0))
        cached_tokens = max(0, int(data.get("cached_tokens", 0) or 0))
        raw_ratio = data.get("cache_hit_ratio")
        if raw_ratio is None:
            cache_hit_ratio = compute_cache_hit_ratio(
                prompt_tokens=prompt_tokens,
                cached_tokens=cached_tokens,
            )
        else:
            cache_hit_ratio = round(max(0.0, min(1.0, float(raw_ratio))), 4)
        blocked = data.get("proactive_blocked_reason")
        version = int(data.get("timing_version", 1))

        def timing(name: str) -> float | None:
            value = _ms(data.get(name))
            # Legacy records filled missing measurements with zero. A zero
            # from the versioned writer, by contrast, is a real measurement.
            return None if version < 2 and value == 0 else value

        return cls(
            turn_id=str(data.get("turn_id", "")),
            channel=str(data.get("channel", "")),
            model_id=str(data.get("model_id", "")),
            recall_ms=timing("recall_ms"),
            compile_ms=timing("compile_ms"),
            llm_ms=timing("llm_ms"),
            delivery_ms=timing("delivery_ms"),
            total_ms=_ms(data.get("total_ms", data.get("total_latency_ms"))),
            timing_version=version,
            attempt=int(data.get("attempt", 1)),
            floor_wait_ms=timing("floor_wait_ms"),
            first_delivery_ms=timing("first_delivery_ms"),
            reply_wait_ms=timing("reply_wait_ms"),
            last_delivery_ms=timing("last_delivery_ms"),
            first_delta_ms=timing("first_delta_ms"),
            consumer_ms=timing("consumer_ms"),
            accounting_ms=timing("accounting_ms"),
            recall_status=str(data.get("recall_status", "unknown")),
            delivery_status=str(data.get("delivery_status", "unknown")),
            parts_sent=data.get("parts_sent"),
            parts_total=data.get("parts_total"),
            prompt_tokens=prompt_tokens,
            completion_tokens=completion_tokens,
            cached_tokens=cached_tokens,
            cache_hit_ratio=cache_hit_ratio,
            memory_hits=max(0, int(data.get("memory_hits", 0) or 0)),
            proactive_blocked_reason=str(blocked) if blocked is not None else None,
            created_at=str(data.get("created_at") or datetime.now(UTC).isoformat()),
            static_prefix_hash=str(data.get("static_prefix_hash") or ""),
            ttft_ms=timing("ttft_ms"),
            light_turn=data.get("light_turn") is True,
            budget_overruns=data.get("budget_overruns") is True,
        )


def _attempt_index(records: list[TurnTelemetryRecord], turn_id: str, attempt: int) -> int | None:
    for index in reversed(range(len(records))):
        if (records[index].turn_id, records[index].attempt) == (turn_id, attempt):
            return index
    return None


class TurnTelemetryStore:
    """基于本地 JSON 文件的环形轮次可观测性存储（原子写入）。"""

    def __init__(self, path: Path, *, max_entries: int = DEFAULT_MAX_ENTRIES) -> None:
        if max_entries < 1:
            raise ValueError("max_entries 必须大于等于 1")
        self.path = Path(path)
        self.max_entries = max_entries

    def _read_records(self) -> list[TurnTelemetryRecord]:
        if not self.path.exists():
            return []
        try:
            raw_text = self.path.read_text(encoding="utf-8")
        except OSError:
            return []
        if not raw_text.strip():
            return []
        try:
            data = json.loads(raw_text)
        except (ValueError, TypeError):
            return []
        raw_items = data.get("records") if isinstance(data, Mapping) else data
        if not isinstance(raw_items, list):
            return []
        records: list[TurnTelemetryRecord] = []
        for entry in raw_items:
            if isinstance(entry, Mapping):
                try:
                    records.append(TurnTelemetryRecord.from_dict(entry))
                except (TypeError, ValueError):
                    continue
        return records[-self.max_entries :]

    def _write_atomic(self, records: list[TurnTelemetryRecord]) -> None:
        atomic_write_json(self.path, {
            "max_entries": self.max_entries,
            "records": [record.to_dict() for record in records],
        })

    def record(
        self,
        *,
        turn_id: str,
        channel: str = "",
        model_id: str = "",
        recall_ms: float | None = None,
        compile_ms: float | None = None,
        llm_ms: float | None = None,
        delivery_ms: float | None = None,
        total_ms: float | None = None,
        prompt_tokens: int = 0,
        completion_tokens: int = 0,
        cached_tokens: int = 0,
        memory_hits: int = 0,
        proactive_blocked_reason: str | None = None,
        created_at: str | None = None,
        static_prefix_hash: str = "",
        ttft_ms: float | None = None,
        light_turn: bool = False,
        budget_overruns: bool = False,
        attempt: int = 1,
        floor_wait_ms: float | None = None,
        first_delta_ms: float | None = None,
        consumer_ms: float | None = None,
        accounting_ms: float | None = None,
        recall_status: str = "unknown",
        delivery_status: str = "unknown",
    ) -> TurnTelemetryRecord:
        # Direct callers historically passed four non-overlapping durations.
        # The coordinator always supplies the measured, inclusive wall time.
        if total_ms is None and all(
            value is not None for value in (recall_ms, compile_ms, llm_ms, delivery_ms)
        ):
            total_ms = sum(v or 0 for v in (recall_ms, compile_ms, llm_ms, delivery_ms))
        safe_prompt = max(0, int(prompt_tokens))
        safe_completion = max(0, int(completion_tokens))
        safe_cached = max(0, int(cached_tokens))
        safe_memory_hits = max(0, int(memory_hits))
        ratio = compute_cache_hit_ratio(
            prompt_tokens=safe_prompt,
            cached_tokens=safe_cached,
        )

        entry = TurnTelemetryRecord(
            turn_id=str(turn_id),
            channel=str(channel),
            model_id=str(model_id),
            recall_ms=_ms(recall_ms),
            compile_ms=_ms(compile_ms),
            llm_ms=_ms(llm_ms),
            delivery_ms=_ms(delivery_ms),
            total_ms=_ms(total_ms),
            prompt_tokens=safe_prompt,
            completion_tokens=safe_completion,
            cached_tokens=safe_cached,
            cache_hit_ratio=ratio,
            memory_hits=safe_memory_hits,
            proactive_blocked_reason=proactive_blocked_reason,
            created_at=created_at or datetime.now(UTC).isoformat(),
            static_prefix_hash=static_prefix_hash,
            ttft_ms=_ms(ttft_ms),
            attempt=attempt,
            floor_wait_ms=_ms(floor_wait_ms),
            first_delta_ms=_ms(first_delta_ms),
            consumer_ms=_ms(consumer_ms),
            accounting_ms=_ms(accounting_ms),
            recall_status=recall_status,
            delivery_status=delivery_status,
            light_turn=light_turn,
            budget_overruns=budget_overruns,
        )

        with lock_json(self.path):
            records = self._read_records()
            index = _attempt_index(records, entry.turn_id, attempt)
            if index is None:
                records.append(entry)
            else:
                previous = records[index]
                # 终帧发布后，桥可能先于生成任务的收尾写入。
                # 即使没有一段得到确认，也要保留投递状态和端到端耗时。
                if previous.parts_total is not None:
                    entry = replace(
                        entry, created_at=created_at or previous.created_at,
                        delivery_status=previous.delivery_status, delivery_ms=previous.delivery_ms,
                        reply_wait_ms=previous.reply_wait_ms,
                        first_delivery_ms=previous.first_delivery_ms, last_delivery_ms=previous.last_delivery_ms,
                        total_ms=previous.total_ms if previous.total_ms is not None else entry.total_ms,
                        parts_sent=previous.parts_sent, parts_total=previous.parts_total,
                    )
                records[index] = entry
            self._write_atomic(records[-self.max_entries :])
        return entry

    def get(self, turn_id: str, *, attempt: int | None = None) -> dict[str, Any] | None:
        for record in reversed(self._read_records()):
            if record.turn_id == turn_id and (attempt is None or record.attempt == attempt):
                return record.to_dict()
        return None

    def record_delivery(
        self, *, turn_id: str, attempt: int, delivery_status: str, delivery_ms: float | None,
        first_delivery_ms: float | None, last_delivery_ms: float | None, total_ms: float | None,
        parts_sent: int, parts_total: int, channel: str | None = None,
        reply_wait_ms: float | None = None,
    ) -> bool:
        """平台桥可先登记当前渠道的投递。未提供渠道时只补已有尝试。"""
        with lock_json(self.path):
            records = self._read_records()
            index = _attempt_index(records, turn_id, attempt)
            if index is None:
                if not channel:
                    return False
                # 生成统计仍在收尾。未测得的耗时留空，不计入均值。
                index = len(records)
                records.append(TurnTelemetryRecord(
                    turn_id=turn_id, attempt=attempt, channel=channel, model_id="",
                    recall_ms=None, compile_ms=None, llm_ms=None, delivery_ms=None, total_ms=None,
                    prompt_tokens=0, completion_tokens=0, cached_tokens=0, cache_hit_ratio=0.0, memory_hits=0,
                ))
            current = records[index]
            if (channel is not None and current.channel != channel) or current.parts_total not in (None, parts_total):
                return False
            # 同一计划的旧快照已被较新的累计结果覆盖。按幂等成功处理，不回退。
            if ((current.parts_sent is not None and current.parts_sent > parts_sent)
                    or (current.delivery_status == "confirmed" and delivery_status != "confirmed")):
                return True
            updated = replace(
                current, delivery_status=delivery_status, parts_sent=parts_sent, parts_total=parts_total,
            )
            # 续发、对账读回使用原来的实测耗时，不能拿重放时钟补首末段。
            if delivery_ms is not None:
                updated = replace(
                    updated, delivery_ms=_ms(delivery_ms), first_delivery_ms=_ms(first_delivery_ms),
                    reply_wait_ms=(
                        _ms(reply_wait_ms) if parts_sent and first_delivery_ms is not None
                        and reply_wait_ms is not None and reply_wait_ms >= first_delivery_ms >= 0 else None
                    ),
                    last_delivery_ms=_ms(last_delivery_ms), total_ms=_ms(total_ms),
                )
            if updated != current:
                records[index] = updated
                self._write_atomic(records[-self.max_entries :])
            return True

    def list_recent(self, limit: int = 30) -> list[dict[str, Any]]:
        if limit <= 0:
            return []
        records = self._read_records()
        recent = list(reversed(records))[:limit]
        return [record.to_dict() for record in recent]

    def summarize(self) -> dict[str, Any]:
        records = self._read_records()
        total_turns = len(records)
        if total_turns == 0:
            return {
                "total_turns": 0,
                "avg_total_ms": 0.0,
                "avg_recall_ms": 0.0,
                "avg_llm_ms": 0.0,
                "total_prompt_tokens": 0,
                "total_completion_tokens": 0,
                "total_cached_tokens": 0,
                "avg_cache_hit_ratio": 0.0,
            }

        total_prompt = sum(r.prompt_tokens for r in records)
        total_completion = sum(r.completion_tokens for r in records)
        total_cached = sum(r.cached_tokens for r in records)
        avg_cache_hit_ratio = compute_cache_hit_ratio(
            prompt_tokens=total_prompt,
            cached_tokens=total_cached,
        )
        return {
            "total_turns": total_turns,
            "avg_total_ms": _mean([r.total_ms for r in records]),
            "avg_recall_ms": _mean([r.recall_ms for r in records]),
            "avg_llm_ms": _mean([r.llm_ms for r in records]),
            "total_prompt_tokens": total_prompt,
            "total_completion_tokens": total_completion,
            "total_cached_tokens": total_cached,
            "avg_cache_hit_ratio": avg_cache_hit_ratio,
        }


__all__ = [
    "DEFAULT_MAX_ENTRIES",
    "TURN_TELEMETRY_FILENAME",
    "TurnTelemetryRecord",
    "TurnTelemetryStore",
    "compute_cache_hit_ratio",
]
