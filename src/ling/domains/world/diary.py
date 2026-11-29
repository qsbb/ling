"""角色主观日记存储（World 域）。

硬规则：
- 日记记录的是角色的主观感受与生活随笔，``origin`` 恒为 ``"subjective_diary"``，
  ``fact_eligible`` 恒为 ``False``，绝不进入或污染用户的客观事实记忆。
- 持久化采用同目录临时文件 + ``os.replace`` 原子写入，避免并发读取或崩溃留下半截 JSON。
"""

from __future__ import annotations

import json
import os as os  # 兼容既有的原子替换故障注入。
from collections.abc import Mapping, Sequence
from dataclasses import asdict, dataclass, field
from datetime import UTC, datetime
from pathlib import Path
from typing import Any
from uuid import uuid4

from ling.infra.json_store import atomic_write_json as _atomic_write_json

DIARY_FILENAME = "diary.json"
DIARY_ORIGIN = "subjective_diary"
MAX_TITLE_LENGTH = 120
MAX_CONTENT_LENGTH = 4000
MAX_MOOD_LENGTH = 32
MAX_WEATHER_NOTE_LENGTH = 200


@dataclass(frozen=True)
class DiaryEntry:
    """单条角色主观日记。"""

    entry_id: str
    date: str
    title: str
    content: str
    mood: str = "calm"
    weather_note: str | None = None
    origin: str = DIARY_ORIGIN
    fact_eligible: bool = False
    source_activity_ids: list[str] = field(default_factory=list)
    created_at: str = ""

    def __post_init__(self) -> None:
        # 硬规则：无论从何处构造或反序列化，日记永远是主观随笔，不可作为客观事实记忆。
        object.__setattr__(self, "origin", DIARY_ORIGIN)
        object.__setattr__(self, "fact_eligible", False)
        normalized_ids = [
            str(item).strip()
            for item in (self.source_activity_ids or [])
            if str(item).strip()
        ]
        object.__setattr__(self, "source_activity_ids", normalized_ids)

    def to_dict(self) -> dict[str, Any]:
        data = asdict(self)
        data["origin"] = DIARY_ORIGIN
        data["fact_eligible"] = False
        return data

    @classmethod
    def from_dict(cls, data: Mapping[str, Any]) -> DiaryEntry:
        raw_weather = data.get("weather_note")
        weather_note = str(raw_weather).strip() if raw_weather is not None else None
        if weather_note == "":
            weather_note = None
        raw_ids = data.get("source_activity_ids")
        source_ids = list(raw_ids) if isinstance(raw_ids, list) else []
        return cls(
            entry_id=str(data["entry_id"]),
            date=str(data.get("date") or ""),
            title=str(data["title"]),
            content=str(data["content"]),
            mood=str(data.get("mood") or "calm"),
            weather_note=weather_note,
            origin=DIARY_ORIGIN,
            fact_eligible=False,
            source_activity_ids=source_ids,
            created_at=str(data.get("created_at") or ""),
        )


def _validate_title(title: str) -> str:
    cleaned = title.strip()
    if not cleaned:
        raise ValueError("日记标题不能为空")
    if len(cleaned) > MAX_TITLE_LENGTH:
        raise ValueError(f"日记标题不能超过 {MAX_TITLE_LENGTH} 个字符")
    return cleaned


def _validate_content(content: str) -> str:
    cleaned = content.strip()
    if not cleaned:
        raise ValueError("日记正文不能为空")
    if len(cleaned) > MAX_CONTENT_LENGTH:
        raise ValueError(f"日记正文不能超过 {MAX_CONTENT_LENGTH} 个字符")
    return cleaned


def _validate_mood(mood: str) -> str:
    cleaned = (mood or "calm").strip() or "calm"
    if len(cleaned) > MAX_MOOD_LENGTH:
        raise ValueError(f"情绪标签不能超过 {MAX_MOOD_LENGTH} 个字符")
    return cleaned


def _validate_weather_note(weather_note: str | None) -> str | None:
    if weather_note is None:
        return None
    cleaned = weather_note.strip()
    if not cleaned:
        return None
    if len(cleaned) > MAX_WEATHER_NOTE_LENGTH:
        raise ValueError(f"天气备注不能超过 {MAX_WEATHER_NOTE_LENGTH} 个字符")
    return cleaned


class DiaryStore:
    """角色主观日记的本地 JSON 原子存储。"""

    def __init__(self, path: Path) -> None:
        self._path = Path(path)

    @property
    def path(self) -> Path:
        return self._path

    def _load_all(self) -> list[DiaryEntry]:
        if not self._path.exists():
            return []
        try:
            raw = json.loads(self._path.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError):
            return []
        items = raw.get("entries") if isinstance(raw, Mapping) else None
        if not isinstance(items, list):
            return []
        entries: list[DiaryEntry] = []
        for item in items:
            if not isinstance(item, Mapping):
                continue
            try:
                entries.append(DiaryEntry.from_dict(item))
            except (KeyError, TypeError, ValueError):
                continue
        return entries

    def _save_all(self, entries: Sequence[DiaryEntry]) -> None:
        payload = {
            "version": 1,
            "entries": [entry.to_dict() for entry in entries],
        }
        _atomic_write_json(self._path, payload)

    def list_entries(self, limit: int = 30) -> list[DiaryEntry]:
        """按创建时间倒序返回日记条目。"""
        if limit <= 0:
            return []
        entries = self._load_all()
        entries.sort(key=lambda item: item.created_at, reverse=True)
        return entries[:limit]

    def add_entry(
        self,
        title: str,
        content: str,
        *,
        mood: str = "calm",
        weather_note: str | None = None,
        date_str: str | None = None,
        source_activity_ids: Sequence[str] | None = None,
    ) -> DiaryEntry:
        """新增一条角色主观日记并原子落盘。"""
        now = datetime.now(UTC)
        cleaned_date = (date_str or "").strip() or now.date().isoformat()
        entry = DiaryEntry(
            entry_id=f"diary_{uuid4().hex[:12]}",
            date=cleaned_date,
            title=_validate_title(title),
            content=_validate_content(content),
            mood=_validate_mood(mood),
            weather_note=_validate_weather_note(weather_note),
            origin=DIARY_ORIGIN,
            fact_eligible=False,
            source_activity_ids=list(source_activity_ids or []),
            created_at=now.isoformat(),
        )
        entries = self._load_all()
        entries.append(entry)
        self._save_all(entries)
        return entry

    def delete_entry(self, entry_id: str) -> bool:
        """按 entry_id 删除日记；存在并删除返回 True，否则返回 False。"""
        target = (entry_id or "").strip()
        if not target:
            return False
        entries = self._load_all()
        remaining = [item for item in entries if item.entry_id != target]
        if len(remaining) == len(entries):
            return False
        self._save_all(remaining)
        return True


__all__ = [
    "DIARY_FILENAME",
    "DIARY_ORIGIN",
    "DiaryEntry",
    "DiaryStore",
]
