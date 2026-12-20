"""关系地层、可共享的暗梗与关系里程碑。"""

from __future__ import annotations

import json
from collections.abc import Callable
from dataclasses import asdict, dataclass
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Literal

from sqlalchemy import distinct, func, select
from sqlalchemy.ext.asyncio import AsyncSession

from ling.infra.json_store import as_utc, atomic_write_json, lock_json
from ling.infra.models import RelationshipEvent

STRATA_FILENAME = "relationship_strata.json"
RelationalStance = Literal["new", "familiar", "close", "deep_trust"]
StrataVisibility = Literal["subject_private", "group_scope"]
_STANCE_ORDER: tuple[RelationalStance, ...] = ("new", "familiar", "close", "deep_trust")


@dataclass
class SharedSymbol:
    symbol_id: str
    subject_id: str
    visibility: StrataVisibility
    phrase: str
    meaning: str
    hit_count: int
    last_used_at: datetime | None
    source_event_ids: list[str]

    def __post_init__(self) -> None:
        if self.last_used_at is not None:
            self.last_used_at = as_utc(self.last_used_at)


@dataclass
class RelationshipMilestone:
    milestone_id: str
    subject_id: str
    date: str
    title: str
    summary: str
    visibility: StrataVisibility
    source_event_ids: list[str]


@dataclass
class RelationshipTemperature:
    """单段关系的温度账本：记录未化解摩擦、真诚修复与最近互动时间。"""

    subject_id: str
    friction_score: float = 0.0
    repair_score: float = 0.0
    last_interaction_at: str | None = None
    updated_at: str | None = None

    @property
    def net_friction(self) -> float:
        return max(0.0, float(self.friction_score) - float(self.repair_score))



class StrataStore:
    def __init__(self, path: Path) -> None:
        self.path = Path(path)

    def _load(self) -> dict:
        try:
            payload = json.loads(self.path.read_text(encoding="utf-8"))
        except FileNotFoundError:
            return {"version": 1, "symbols": [], "milestones": [], "temperatures": {}}
        if not isinstance(payload.get("temperatures"), dict):
            payload["temperatures"] = {}
        return payload

    def _list(self, collection: str, subject_id: str) -> list[dict]:
        if not self.path.exists():
            return []
        with lock_json(self.path):
            return [item for item in self._load()[collection] if item["subject_id"] == subject_id]

    def list_symbols(self, subject_id: str) -> list[SharedSymbol]:
        return [SharedSymbol(**item) for item in self._list("symbols", subject_id)]

    def list_milestones(self, subject_id: str) -> list[RelationshipMilestone]:
        return [RelationshipMilestone(**item) for item in self._list("milestones", subject_id)]

    def _upsert(self, collection: str, id_key: str, item: dict) -> None:
        with lock_json(self.path):
            payload = self._load()
            records = payload[collection]
            for index, record in enumerate(records):
                if (record["subject_id"], record[id_key]) == (item["subject_id"], item[id_key]):
                    records[index] = item
                    break
            else:
                records.append(item)
            atomic_write_json(self.path, payload)

    def upsert_symbol(self, symbol: SharedSymbol) -> None:
        item = asdict(symbol)
        if symbol.last_used_at is not None:
            item["last_used_at"] = symbol.last_used_at.isoformat()
        self._upsert("symbols", "symbol_id", item)

    def upsert_milestone(self, milestone: RelationshipMilestone) -> None:
        self._upsert("milestones", "milestone_id", asdict(milestone))

    def count_hits(
        self, subject_id: str, *, matches: Callable[[SharedSymbol], bool],
        claim: Callable[[list[str]], list[str] | None],
    ) -> int:
        """Apply all matching increments and the receipt in one file replacement."""
        if not self.path.exists():
            return 0
        with lock_json(self.path):
            payload = self._load()
            keys = claim(payload.get("effect_keys", []))
            if keys is None:
                return 0
            hits = 0
            for record in payload["symbols"]:
                if record["subject_id"] == subject_id and matches(SharedSymbol(**record)):
                    record["hit_count"] += 1
                    hits += 1
            if hits:
                payload["effect_keys"] = keys
                atomic_write_json(self.path, payload)
            return hits

    def claim_symbols(self, symbols: list[SharedSymbol], *, now: datetime) -> list[SharedSymbol]:
        """在锁内核实选择结果仍有效，避免并发轮次重复使用同一暗梗。"""
        if not symbols:
            return []
        current = as_utc(now)
        claimed = []
        with lock_json(self.path):
            payload = self._load()
            records = {(item["subject_id"], item["symbol_id"]): item for item in payload["symbols"]}
            for symbol in symbols:
                item = records.get((symbol.subject_id, symbol.symbol_id))
                if item is not None and SharedSymbol(**item) == symbol:
                    item["last_used_at"] = current.isoformat()
                    claimed.append(symbol)
            if claimed:
                atomic_write_json(self.path, payload)
        return claimed

    def get_temperature(self, subject_id: str) -> RelationshipTemperature:
        if not self.path.exists():
            return RelationshipTemperature(subject_id=subject_id)
        with lock_json(self.path):
            raw = self._load().get("temperatures", {}).get(subject_id)
        if not isinstance(raw, dict):
            return RelationshipTemperature(subject_id=subject_id)
        return RelationshipTemperature(
            subject_id=subject_id,
            friction_score=max(0.0, float(raw.get("friction_score", 0.0))),
            repair_score=max(0.0, float(raw.get("repair_score", 0.0))),
            last_interaction_at=raw.get("last_interaction_at"),
            updated_at=raw.get("updated_at"),
        )

    def _update_temperature(
        self,
        subject_id: str,
        *,
        friction_delta: float = 0.0,
        repair_delta: float = 0.0,
        touch: bool = True,
        now: datetime | None = None,
    ) -> RelationshipTemperature:
        current_iso = as_utc(now or datetime.now(UTC)).isoformat()
        with lock_json(self.path):
            payload = self._load()
            temps = payload.setdefault("temperatures", {})
            raw = temps.get(subject_id) if isinstance(temps.get(subject_id), dict) else {}
            next_temp = RelationshipTemperature(
                subject_id=subject_id,
                friction_score=max(0.0, float(raw.get("friction_score", 0.0)) + max(0.0, float(friction_delta))),
                repair_score=max(0.0, float(raw.get("repair_score", 0.0)) + max(0.0, float(repair_delta))),
                last_interaction_at=current_iso if touch else raw.get("last_interaction_at"),
                updated_at=current_iso,
            )
            temps[subject_id] = asdict(next_temp)
            atomic_write_json(self.path, payload)
        return next_temp

    def record_friction(
        self, subject_id: str, amount: float = 1.0, *, now: datetime | None = None,
    ) -> RelationshipTemperature:
        return self._update_temperature(subject_id, friction_delta=amount, now=now)

    def record_repair(
        self, subject_id: str, amount: float = 1.0, *, now: datetime | None = None,
    ) -> RelationshipTemperature:
        return self._update_temperature(subject_id, repair_delta=amount, now=now)

    def touch_interaction(
        self, subject_id: str, *, now: datetime | None = None,
    ) -> RelationshipTemperature:
        return self._update_temperature(subject_id, now=now)


def derive_stance(
    interaction_days: int,
    meaningful_turns: int,
    milestone_count: int,
    *,
    inactive_days: int = 0,
    friction_score: float = 0.0,
    repair_score: float = 0.0,
) -> RelationalStance:
    if interaction_days >= 30 and meaningful_turns >= 50 and milestone_count >= 3:
        base_idx = 3
    elif interaction_days >= 7 and meaningful_turns >= 15 and milestone_count >= 1:
        base_idx = 2
    elif interaction_days >= 2 and meaningful_turns >= 5:
        base_idx = 1
    else:
        base_idx = 0

    if base_idx == 0:
        return "new"

    inactivity = max(0, int(inactive_days))
    inactivity_drop = 2 if inactivity >= 90 else (1 if inactivity >= 30 else 0)

    net_friction = max(0.0, float(friction_score) - float(repair_score))
    friction_drop = 2 if net_friction >= 3.0 else (1 if net_friction >= 1.0 else 0)

    idx = max(0, base_idx - inactivity_drop - friction_drop)
    # 长期未联系只温和冷却，绝不抹杀历史把熟人一步清零成初识
    if friction_drop == 0:
        idx = max(1, idx)
    return _STANCE_ORDER[idx]


async def stance_for_subject(
    session: AsyncSession, *, actor_id: str, subject_id: str, milestone_count: int,
) -> RelationalStance:
    """以有证据的互动事件统计 UTC 互动日与去重后的轮次。"""
    event = RelationshipEvent
    row = (await session.execute(
        select(
            func.count(distinct(func.date(func.timezone("UTC", event.occurred_at)))),
            func.count(distinct(event.turn_id)),
        ).where(
            event.actor_id == actor_id,
            event.subject_id == subject_id,
            event.turn_id.is_not(None),
            event.origin != "model_inference",
        )
    )).one()
    return derive_stance(row[0], row[1], milestone_count)


def select_symbols_for_context(
    store: StrataStore, *, subject_id: str, is_group: bool, now: datetime | None = None,
    purge_open: bool = False, cooldown_days: int = 7, limit: int = 2,
    visible: Callable[[SharedSymbol], bool] | None = None,
) -> list[SharedSymbol]:
    if purge_open or limit <= 0:
        return []
    cutoff = as_utc(now or datetime.now(UTC)) - timedelta(days=cooldown_days)
    symbols = [
        symbol for symbol in store.list_symbols(subject_id)
        if (not is_group or symbol.visibility == "group_scope")
        and symbol.hit_count >= 2
        and (symbol.last_used_at is None or symbol.last_used_at < cutoff)
        and (visible is None or visible(symbol))
    ]
    return sorted(symbols, key=lambda symbol: (-symbol.hit_count, symbol.symbol_id))[:limit]


_STANCE_HINTS: dict[RelationalStance, str] = {
    "new": "保持礼貌，留一点初识的分寸。",
    "familiar": "可以用熟悉一点的口吻，给彼此留空间。",
    "close": "可以轻松地开个玩笑，偶尔分享自己的小烦恼。",
    "deep_trust": "可以自然地关心对方，也尊重彼此的界限。",
}


def render_relational_context(
    stance: RelationalStance, symbols: list[SharedSymbol], milestones: list[RelationshipMilestone],
    *, is_group: bool = False,
) -> str:
    allowed_symbols = [item for item in symbols if not is_group or item.visibility == "group_scope"][:2]
    allowed_milestones = [item for item in milestones if not is_group or item.visibility == "group_scope"]
    if stance == "new" and not allowed_symbols and not allowed_milestones:
        return ""
    lines = [_STANCE_HINTS[stance]]
    lines.extend(f"熟悉的说法（顺口才提）：{item.phrase}（{item.meaning[:120]}）" for item in allowed_symbols)
    if allowed_milestones:
        item = max(allowed_milestones, key=lambda entry: (entry.date, entry.milestone_id))
        lines.append(f"共同经历：{item.title}（{item.summary[:120]}）")
    return "\n".join(lines)
