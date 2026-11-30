"""Pre-send checks and a durable at-most-once delivery ledger."""

from __future__ import annotations

import json
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from ling.infra.json_store import as_utc, atomic_write_json, lock_json


@dataclass(frozen=True)
class PreSendAuthSnapshot:
    message_withdrawn: bool = False
    connection_alive: bool = True
    expected_persona_id: str = ""
    current_persona_id: str = ""
    expected_window_id: str = ""
    current_window_id: str = ""


def verify_pre_send_auth(snap: PreSendAuthSnapshot) -> tuple[bool, str]:
    if snap.message_withdrawn:
        return False, "message_withdrawn"
    if not snap.connection_alive:
        return False, "connection_lost"
    if snap.expected_persona_id != snap.current_persona_id:
        return False, "persona_drift"
    if snap.expected_window_id != snap.current_window_id:
        return False, "window_drift"
    return True, "ok"


class DeliveryLedgerStore:
    """Claim a key durably before sending, then record the attempt's outcome.

    Only a confirmed failure without a side effect can reopen a key. Run startup
    recovery before accepting new sends and after the prior sender has stopped.
    """

    def __init__(self, path: Path) -> None:
        self.path = Path(path)

    def _load(self) -> dict[str, dict[str, Any]]:
        try:
            records = json.loads(self.path.read_text(encoding="utf-8"))
        except FileNotFoundError:
            return {}
        if not isinstance(records, dict):
            raise ValueError("delivery ledger must contain a JSON object")
        return records

    def begin_attempt(
        self, delivery_key: str, *, kind: str, now: datetime | None = None
    ) -> tuple[bool, str]:
        with lock_json(self.path):
            records = self._load()
            if delivery_key in records:
                status = records[delivery_key].get("status")
                if status != "failed_retryable":
                    return False, status if isinstance(status, str) else "invalid_status"
            records[delivery_key] = {
                "kind": kind,
                "status": "inflight",
                "started_at": as_utc(now or datetime.now(UTC)).isoformat(),
            }
            atomic_write_json(self.path, records)
        return True, "ok"

    def _finish(self, delivery_key: str, status: str, reason: str | None = None) -> None:
        with lock_json(self.path):
            records = self._load()
            record = records.get(delivery_key)
            if record is None or record.get("status") != "inflight":
                return
            record["status"] = status
            if reason is not None:
                record["reason"] = reason
            atomic_write_json(self.path, records)

    def mark_sent(self, delivery_key: str) -> None:
        self._finish(delivery_key, "sent")

    def mark_failed_retryable(self, delivery_key: str, reason: str) -> None:
        self._finish(delivery_key, "failed_retryable", reason)

    def mark_unknown_timeout(self, delivery_key: str, reason: str) -> None:
        self._finish(delivery_key, "unknown_timeout", reason)

    def recover_interrupted_on_startup(self) -> int:
        with lock_json(self.path):
            records = self._load()
            interrupted = 0
            for record in records.values():
                if record.get("status") == "inflight":
                    record["status"] = "interrupted"
                    interrupted += 1
            if interrupted:
                atomic_write_json(self.path, records)
            return interrupted
