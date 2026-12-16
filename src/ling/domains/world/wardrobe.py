"""角色衣橱与单日穿搭一致性存储（World 域）。

硬规则：
- 使用 ``ling.infra.json_store``（``lock_json`` + ``atomic_write_json``）将衣橱单品与
  按 ``(actor_id, date_str)`` 锁定的每日穿搭原子持久化到 ``wardrobe.json``。
- 同一角色在同一自然日内，跨对话与自拍生图始终复用已选定的 ``DailyOutfit``，
  除非发生显式换装事件（``change_daily_outfit`` 或 ``force_change=True``）。
"""

from __future__ import annotations

import hashlib
import json
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Literal

from ling.infra.json_store import atomic_write_json, lock_json

WARDROBE_FILENAME = "wardrobe.json"
WARDROBE_SCHEMA_VERSION = 1

WeatherSuitability = Literal["sunny", "rainy", "cold", "hot", "indoor", "any"]
OutfitFormality = Literal["home", "casual", "outing"]

VALID_WEATHER_SUITABILITY: frozenset[str] = frozenset(
    {"sunny", "rainy", "cold", "hot", "indoor", "any"}
)
VALID_FORMALITIES: frozenset[str] = frozenset({"home", "casual", "outing"})


@dataclass(frozen=True)
class OutfitItem:
    """单件/单套衣橱穿搭定义。"""

    outfit_id: str
    name: str
    description_zh: str
    prompt_tags_en: str
    weather_suitability: list[WeatherSuitability] = field(default_factory=lambda: ["any"])
    formality: OutfitFormality = "casual"

    def __post_init__(self) -> None:
        clean_id = (self.outfit_id or "").strip()
        clean_name = (self.name or "").strip()
        clean_desc = (self.description_zh or "").strip()
        clean_tags = (self.prompt_tags_en or "").strip()
        if not clean_id:
            raise ValueError("outfit_id must not be empty")
        if not clean_name:
            raise ValueError("outfit name must not be empty")
        if not clean_desc:
            raise ValueError("description_zh must not be empty")
        if not clean_tags:
            raise ValueError("prompt_tags_en must not be empty")

        raw_suitability = list(self.weather_suitability or ["any"])
        normalized_suitability: list[WeatherSuitability] = []
        for tag in raw_suitability:
            cleaned_tag = str(tag).strip().lower()
            if cleaned_tag not in VALID_WEATHER_SUITABILITY:
                raise ValueError(f"invalid weather_suitability tag: {tag!r}")
            if cleaned_tag not in normalized_suitability:
                normalized_suitability.append(cleaned_tag)  # type: ignore[arg-type]
        if not normalized_suitability:
            normalized_suitability = ["any"]

        clean_formality = str(self.formality or "").strip().lower()
        if clean_formality not in VALID_FORMALITIES:
            raise ValueError(f"invalid formality: {self.formality!r}")

        object.__setattr__(self, "outfit_id", clean_id)
        object.__setattr__(self, "name", clean_name)
        object.__setattr__(self, "description_zh", clean_desc)
        object.__setattr__(self, "prompt_tags_en", clean_tags)
        object.__setattr__(self, "weather_suitability", normalized_suitability)
        object.__setattr__(self, "formality", clean_formality)

    def to_dict(self) -> dict[str, Any]:
        return {
            "outfit_id": self.outfit_id,
            "name": self.name,
            "description_zh": self.description_zh,
            "prompt_tags_en": self.prompt_tags_en,
            "weather_suitability": list(self.weather_suitability),
            "formality": self.formality,
        }

    @classmethod
    def from_dict(cls, data: Mapping[str, Any]) -> OutfitItem:
        raw_suitability = data.get("weather_suitability")
        suitability = list(raw_suitability) if isinstance(raw_suitability, list) else ["any"]
        return cls(
            outfit_id=str(data["outfit_id"]),
            name=str(data["name"]),
            description_zh=str(data["description_zh"]),
            prompt_tags_en=str(data["prompt_tags_en"]),
            weather_suitability=suitability,  # type: ignore[arg-type]
            formality=str(data.get("formality") or "casual"),  # type: ignore[arg-type]
        )


@dataclass(frozen=True)
class DailyOutfit:
    """某角色在某自然日锁定的穿搭快照。"""

    date_str: str
    actor_id: str
    outfit_id: str
    name: str
    description_zh: str
    prompt_tags_en: str
    reason: str = ""

    def __post_init__(self) -> None:
        clean_date = (self.date_str or "").strip()
        clean_actor = (self.actor_id or "").strip()
        clean_outfit_id = (self.outfit_id or "").strip()
        clean_name = (self.name or "").strip()
        if not clean_date:
            raise ValueError("date_str must not be empty")
        if not clean_actor:
            raise ValueError("actor_id must not be empty")
        if not clean_outfit_id:
            raise ValueError("outfit_id must not be empty")
        if not clean_name:
            raise ValueError("name must not be empty")

        object.__setattr__(self, "date_str", clean_date)
        object.__setattr__(self, "actor_id", clean_actor)
        object.__setattr__(self, "outfit_id", clean_outfit_id)
        object.__setattr__(self, "name", clean_name)
        object.__setattr__(self, "description_zh", (self.description_zh or "").strip())
        object.__setattr__(self, "prompt_tags_en", (self.prompt_tags_en or "").strip())
        object.__setattr__(self, "reason", (self.reason or "").strip())

    def to_dict(self) -> dict[str, Any]:
        return {
            "date_str": self.date_str,
            "actor_id": self.actor_id,
            "outfit_id": self.outfit_id,
            "name": self.name,
            "description_zh": self.description_zh,
            "prompt_tags_en": self.prompt_tags_en,
            "reason": self.reason,
        }

    @classmethod
    def from_dict(cls, data: Mapping[str, Any]) -> DailyOutfit:
        return cls(
            date_str=str(data["date_str"]),
            actor_id=str(data["actor_id"]),
            outfit_id=str(data["outfit_id"]),
            name=str(data["name"]),
            description_zh=str(data.get("description_zh") or ""),
            prompt_tags_en=str(data.get("prompt_tags_en") or ""),
            reason=str(data.get("reason") or ""),
        )


def _daily_key(actor_id: str, date_str: str) -> str:
    return f"{actor_id.strip()}::{date_str.strip()}"


class WardrobeStore:
    """角色衣橱与单日穿搭记录的原子 JSON 存储。"""

    def __init__(self, path: Path) -> None:
        raw = Path(path)
        self.path = raw / WARDROBE_FILENAME if (raw.is_dir() or raw.suffix == "") else raw

    def _read_unlocked(self) -> tuple[list[OutfitItem], dict[str, DailyOutfit]]:
        if not self.path.exists():
            return [], {}
        try:
            raw = json.loads(self.path.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError):
            return [], {}
        if not isinstance(raw, Mapping):
            return [], {}

        items: list[OutfitItem] = []
        raw_items = raw.get("items")
        if isinstance(raw_items, list):
            for entry in raw_items:
                if not isinstance(entry, Mapping):
                    continue
                try:
                    items.append(OutfitItem.from_dict(entry))
                except (KeyError, TypeError, ValueError):
                    continue

        daily_map: dict[str, DailyOutfit] = {}
        raw_daily = raw.get("daily_outfits")
        if isinstance(raw_daily, Mapping):
            for key, entry in raw_daily.items():
                if not isinstance(entry, Mapping):
                    continue
                try:
                    daily = DailyOutfit.from_dict(entry)
                    daily_map[str(key)] = daily
                except (KeyError, TypeError, ValueError):
                    continue

        return items, daily_map

    def _write_unlocked(
        self,
        items: Sequence[OutfitItem],
        daily_map: Mapping[str, DailyOutfit],
    ) -> None:
        payload = {
            "schema_version": WARDROBE_SCHEMA_VERSION,
            "items": [item.to_dict() for item in items],
            "daily_outfits": {key: val.to_dict() for key, val in daily_map.items()},
        }
        atomic_write_json(self.path, payload)

    def list_items(self) -> list[OutfitItem]:
        with lock_json(self.path):
            items, _ = self._read_unlocked()
            return items

    def get_item(self, outfit_id: str) -> OutfitItem | None:
        target = (outfit_id or "").strip()
        if not target:
            return None
        with lock_json(self.path):
            items, _ = self._read_unlocked()
            for item in items:
                if item.outfit_id == target:
                    return item
            return None

    def upsert_item(self, item: OutfitItem) -> OutfitItem:
        with lock_json(self.path):
            items, daily_map = self._read_unlocked()
            updated: list[OutfitItem] = []
            replaced = False
            for existing in items:
                if existing.outfit_id == item.outfit_id:
                    updated.append(item)
                    replaced = True
                else:
                    updated.append(existing)
            if not replaced:
                updated.append(item)
            self._write_unlocked(updated, daily_map)
            return item

    add_item = upsert_item

    def set_items(self, items: Sequence[OutfitItem]) -> list[OutfitItem]:
        deduped: list[OutfitItem] = []
        seen: set[str] = set()
        for item in items:
            if item.outfit_id not in seen:
                seen.add(item.outfit_id)
                deduped.append(item)
        with lock_json(self.path):
            _, daily_map = self._read_unlocked()
            self._write_unlocked(deduped, daily_map)
            return list(deduped)

    def remove_item(self, outfit_id: str, *, today: tuple[str, str] | None = None) -> bool:
        target = (outfit_id or "").strip()
        if not target:
            return False
        with lock_json(self.path):
            items, daily_map = self._read_unlocked()
            kept = [item for item in items if item.outfit_id != target]
            if len(kept) == len(items):
                return False
            if today:
                key = _daily_key(*today)
                if key in daily_map and daily_map[key].outfit_id == target:
                    del daily_map[key]
            self._write_unlocked(kept, daily_map)
            return True

    def get_daily_outfit(self, actor_id: str, date_str: str) -> DailyOutfit | None:
        clean_actor = (actor_id or "").strip()
        clean_date = (date_str or "").strip()
        if not clean_actor or not clean_date:
            return None
        key = _daily_key(clean_actor, clean_date)
        with lock_json(self.path):
            _, daily_map = self._read_unlocked()
            return daily_map.get(key)

    def save_daily_outfit(self, daily: DailyOutfit) -> DailyOutfit:
        key = _daily_key(daily.actor_id, daily.date_str)
        with lock_json(self.path):
            items, daily_map = self._read_unlocked()
            daily_map[key] = daily
            self._write_unlocked(items, daily_map)
            return daily

    def change_daily_outfit(
        self,
        *,
        actor_id: str,
        date_str: str,
        outfit_id: str,
        reason: str = "explicit_change",
    ) -> DailyOutfit | None:
        """显式换装事件：切换到衣橱内指定的 ``outfit_id`` 并覆盖当日记录。"""
        clean_actor = (actor_id or "").strip()
        clean_date = (date_str or "").strip()
        target_id = (outfit_id or "").strip()
        if not clean_actor or not clean_date or not target_id:
            return None

        with lock_json(self.path):
            items, daily_map = self._read_unlocked()
            matched = next((item for item in items if item.outfit_id == target_id), None)
            if matched is None:
                return None
            daily = DailyOutfit(
                date_str=clean_date,
                actor_id=clean_actor,
                outfit_id=matched.outfit_id,
                name=matched.name,
                description_zh=matched.description_zh,
                prompt_tags_en=matched.prompt_tags_en,
                reason=(reason or "explicit_change").strip(),
            )
            daily_map[_daily_key(clean_actor, clean_date)] = daily
            self._write_unlocked(items, daily_map)
            return daily

    def clear_daily_outfit(self, actor_id: str, date_str: str) -> bool:
        clean_actor = (actor_id or "").strip()
        clean_date = (date_str or "").strip()
        if not clean_actor or not clean_date:
            return False
        key = _daily_key(clean_actor, clean_date)
        with lock_json(self.path):
            items, daily_map = self._read_unlocked()
            if key not in daily_map:
                return False
            del daily_map[key]
            self._write_unlocked(items, daily_map)
            return True


def _infer_weather_tags(weather_condition: str | None) -> list[WeatherSuitability]:
    """将中英文或 WMO 天气描述归一化为标准穿搭天气标签。"""
    raw = (weather_condition or "").strip().lower()
    if not raw:
        return []

    tags: list[WeatherSuitability] = []

    def _add(tag: WeatherSuitability) -> None:
        if tag not in tags:
            tags.append(tag)

    if any(
        kw in raw
        for kw in ("rain", "rainy", "drizzle", "shower", "storm", "thunder", "雨", "雷", "阵雨")
    ):
        _add("rainy")
    if any(
        kw in raw
        for kw in (
            "cold",
            "chilly",
            "freezing",
            "frost",
            "snow",
            "winter",
            "冷",
            "寒",
            "冻",
            "雪",
            "降温",
            "冰",
        )
    ):
        _add("cold")
    if any(
        kw in raw
        for kw in ("hot", "heat", "scorching", "sweltering", "热", "高温", "炎热", "酷暑", "闷热")
    ):
        _add("hot")
    if any(kw in raw for kw in ("sunny", "clear", "fair", "晴")):
        _add("sunny")
    if any(kw in raw for kw in ("indoor", "home", "室内", "居家")):
        _add("indoor")
    if raw == "any":
        _add("any")

    return tags


def _score_outfit(
    item: OutfitItem,
    *,
    actor_id: str,
    date_str: str,
    weather_tags: Sequence[WeatherSuitability],
    is_outing: bool,
    exclude_outfit_id: str | None = None,
) -> tuple[int, str]:
    score = 0
    if exclude_outfit_id and item.outfit_id == exclude_outfit_id:
        score -= 100

    # 天气匹配权重
    matched_weather = [tag for tag in weather_tags if tag in item.weather_suitability]
    if matched_weather:
        score += 45 * len(matched_weather)
    elif weather_tags and "any" in item.weather_suitability:
        score += 12
    elif not weather_tags:
        if not is_outing and "indoor" in item.weather_suitability:
            score += 15
        elif "any" in item.weather_suitability:
            score += 10

    # 场合（居家/休闲/外出）匹配权重
    if is_outing:
        if item.formality == "outing":
            score += 30
        elif item.formality == "casual":
            score += 15
        elif item.formality == "home":
            score -= 25
    else:
        if item.formality == "home":
            score += 22
        elif item.formality == "casual":
            score += 18
        elif item.formality == "outing":
            score -= 5

    digest = hashlib.sha256(
        f"{actor_id}:{date_str}:{item.outfit_id}".encode()
    ).hexdigest()
    return score, digest


def _format_selection_reason(
    weather_tags: Sequence[WeatherSuitability],
    *,
    is_outing: bool,
    force_change: bool,
) -> str:
    parts: list[str] = []
    if force_change:
        parts.append("explicit_change")
    if weather_tags:
        parts.append(f"weather={'+'.join(weather_tags)}")
    parts.append("outing" if is_outing else "indoor_or_casual")
    return ", ".join(parts)


def select_or_get_daily_outfit(
    store: WardrobeStore,
    *,
    actor_id: str,
    date_str: str,
    weather_condition: str | None = None,
    is_outing: bool = False,
    force_change: bool = False,
) -> DailyOutfit | None:
    """获取或为当日选定一套一致穿搭；衣橱为空时返回 ``None``。"""
    clean_actor = (actor_id or "").strip()
    clean_date = (date_str or "").strip()
    if not clean_actor or not clean_date:
        return None

    key = _daily_key(clean_actor, clean_date)
    weather_tags = _infer_weather_tags(weather_condition)

    with lock_json(store.path):
        items, daily_map = store._read_unlocked()
        existing = daily_map.get(key)
        if existing is not None and not force_change:
            return existing

        if not items:
            return None

        previous_id = existing.outfit_id if (existing is not None and force_change) else None
        chosen = max(
            items,
            key=lambda item: _score_outfit(
                item,
                actor_id=clean_actor,
                date_str=clean_date,
                weather_tags=weather_tags,
                is_outing=is_outing,
                exclude_outfit_id=previous_id if len(items) > 1 else None,
            ),
        )
        daily = DailyOutfit(
            date_str=clean_date,
            actor_id=clean_actor,
            outfit_id=chosen.outfit_id,
            name=chosen.name,
            description_zh=chosen.description_zh,
            prompt_tags_en=chosen.prompt_tags_en,
            reason=_format_selection_reason(
                weather_tags,
                is_outing=is_outing,
                force_change=force_change,
            ),
        )
        daily_map[key] = daily
        store._write_unlocked(items, daily_map)
        return daily


__all__ = [
    "DailyOutfit",
    "OutfitFormality",
    "OutfitItem",
    "VALID_FORMALITIES",
    "VALID_WEATHER_SUITABILITY",
    "WARDROBE_FILENAME",
    "WARDROBE_SCHEMA_VERSION",
    "WardrobeStore",
    "WeatherSuitability",
    "select_or_get_daily_outfit",
]
