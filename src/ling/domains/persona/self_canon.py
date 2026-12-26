"""角色自述台账（Self-Canon）：记录角色关于自身说过的话并与日程对账。"""

from __future__ import annotations

import json
import re
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field, replace
from datetime import UTC, datetime
from hashlib import sha256
from pathlib import Path
from typing import Any, Literal
from uuid import uuid4

from ling.infra.json_store import as_utc, atomic_write_json, lock_json

SELF_CANON_FILENAME = "self_canon.json"
SELF_CANON_SCHEMA_VERSION = 1
SELF_CANON_CONTEXT_LIMIT = 8

SelfCanonCategory = Literal["meal", "activity", "preference", "plan", "experience"]
SelfCanonSource = Literal["reply", "agenda", "diary"]
SelfCanonVisibility = Literal["actor_public", "subject_private"]

_VALID_CATEGORIES = frozenset({"meal", "activity", "preference", "plan", "experience"})
_VALID_SOURCES = frozenset({"reply", "agenda", "diary"})
_VALID_VISIBILITIES = frozenset({"actor_public", "subject_private"})

_SENTENCE_SPLIT_RE = re.compile(r"(?<=[。！？!?\n；;])+")
_CLAUSE_SPLIT_RE = re.compile(r"[，,、]+")
_WHITESPACE_RE = re.compile(r"\s+")
_TRAILING_PUNCT_RE = re.compile(r"[。！？!?；;，,、\s]+$")

_HYPOTHETICAL_RE = re.compile(
    r"(?:如果|要是|假如|假设|万一|倘若|就算|哪怕|除非|差点|本来想|本来打算|若是我|要是能)"
)
_QUESTION_RE = re.compile(
    r"(?:[?？]\s*$|(?:吗|嘛|么|呢)[?？]?$|是不是|有没有|要不要|能不能|会不会|难道|怎么会|哪儿|哪里|什么呀)"
)
_OTHER_SPEAKER_RE = re.compile(r"(?:你说|他说|她说|有人说|别人说|你觉得我|别以为我)")

_EXTRACTION_RULES: tuple[tuple[SelfCanonCategory, re.Pattern[str]], ...] = (
    (
        "meal",
        re.compile(
            r"我(?:今天|刚刚?|刚才|中午|早上|上午|下午|晚上|昨晚|昨天|刚|才|已经)?"
            r"(?:吃了|喝了|点了|煮了|做了|刚吃|刚喝|吃过|喝过|吃的是|喝的是)"
            r"([^，,。！？!?；;\n]{1,24})"
        ),
    ),
    (
        "plan",
        re.compile(
            r"我(?:今天|明天|后天|周末|这周末|下周|今晚|待会儿?|一会儿|等会儿?|等下|最近|接下来)?"
            r"(?:打算|准备|计划|想去|要去|决定去?)"
            r"([^，,。！？!?；;\n]{2,28})"
        ),
    ),
    (
        "preference",
        re.compile(
            r"我(?:平时|其实|一直|还是|向来|比较|很|挺|超|超级|最|不太|不怎么|从来不|不|有点)?"
            r"(?:喜欢|爱吃|爱喝|爱看|爱玩|偏爱|钟爱|不喜欢|讨厌|不爱吃|不爱喝|受不了)"
            r"([^，,。！？!?；;\n]{1,24})"
        ),
    ),
    (
        "experience",
        re.compile(
            r"我(?:以前|之前|曾经|小时候|去年|上个月|上次|有一次|以前也)"
            r"(?:去过|做过|学过|看过|玩过|住过|遇到过|试过|经历过|当过)"
            r"([^，,。！？!?；;\n]{1,28})"
        ),
    ),
    (
        "activity",
        re.compile(
            r"我(?:今天|刚刚?|刚才|现在|正在|正|上午|下午|晚上|昨晚|昨天)?"
            r"(?:去了|去过|在家|出门|逛了|看了|听了|玩了|跑了|练了|画了|写了|读了|睡了|醒了|忙着|刚从)"
            r"([^，,。！？!?；;\n]{1,28})"
        ),
    ),
)

_INDOOR_REST_KEYWORDS = (
    "在家",
    "宅家",
    "窝在家",
    "不出门",
    "休息",
    "睡觉",
    "午睡",
    "躺平",
    "躺着",
)
_OUTDOOR_KEYWORDS = (
    "出门",
    "逛街",
    "外出",
    "散步",
    "看展",
    "聚餐",
    "约会",
    "去公园",
    "去商场",
    "去超市",
    "出差",
    "旅行",
    "旅游",
    "通勤",
    "上班",
)
_WORK_BUSY_KEYWORDS = ("加班", "开会", "工作", "写代码", "赶稿", "上课", "考试")
_LEISURE_SLEEP_KEYWORDS = ("睡觉", "午睡", "休息", "躺平", "放假", "打游戏", "追剧")

_MEAL_SLOTS: tuple[tuple[str, tuple[str, ...]], ...] = (
    ("早餐", ("早饭", "早餐")),
    ("午餐", ("午饭", "午餐", "中饭")),
    ("晚餐", ("晚饭", "晚餐")),
    ("夜宵", ("夜宵", "宵夜")),
)
_SKIP_MEAL_KEYWORDS = ("不吃", "跳过", "禁食", "断食", "节食")
_FOOD_RE = re.compile(
    r"(?:吃了|喝了|吃过|喝过|去吃|想吃|准备吃|打算吃|安排吃|吃|喝)"
    r"(?:了|过|点|一顿|一碗|一份|一杯)?"
    r"([\u4e00-\u9fff]{1,8})"
)
_GENERIC_FOOD_WORDS = frozenset(
    {"饭", "早饭", "早餐", "午饭", "午餐", "中饭", "晚饭", "晚餐", "夜宵", "宵夜", "东西", "点东西", "一点", "一下"}
)


def _normalize_statement(text: str) -> str:
    cleaned = _WHITESPACE_RE.sub("", text).strip()
    return _TRAILING_PUNCT_RE.sub("", cleaned)


@dataclass(frozen=True)
class SelfCanonEntry:
    entry_id: str
    actor_id: str
    category: SelfCanonCategory
    statement: str
    source: SelfCanonSource
    visibility: SelfCanonVisibility
    subject_id: str | None
    created_at: datetime
    expires_at: datetime | None = None
    superseded: bool = False
    source_message_id: str | None = field(default=None, repr=False)
    reference_digest: str | None = field(default=None, repr=False)

    def __post_init__(self) -> None:
        if self.source_message_id is not None and (
            not isinstance(self.source_message_id, str)
            or not re.fullmatch(r"[A-Za-z0-9_-]{1,64}", self.source_message_id)
            or self.source != "reply" or self.visibility != "subject_private" or not self.subject_id
        ):
            raise ValueError("invalid private reply reference")
        if self.category not in _VALID_CATEGORIES:
            raise ValueError(f"invalid category: {self.category!r}")
        if self.source not in _VALID_SOURCES:
            raise ValueError(f"invalid source: {self.source!r}")
        if self.visibility not in _VALID_VISIBILITIES:
            raise ValueError(f"invalid visibility: {self.visibility!r}")
        statement = self.statement.strip()
        if self.reference_digest is not None:
            if (not self.source_message_id or statement or not isinstance(self.reference_digest, str)
                    or not re.fullmatch(r"[0-9a-f]{64}", self.reference_digest)):
                raise ValueError("invalid scoped reference")
        elif not statement:
            raise ValueError("statement must not be empty")
        object.__setattr__(self, "statement", statement)
        object.__setattr__(self, "created_at", as_utc(self.created_at))
        if self.expires_at is not None:
            object.__setattr__(self, "expires_at", as_utc(self.expires_at))

    def as_reference(self, setting_source: str) -> SelfCanonEntry:
        """Keep only a lookup key when this reply depends on an editable, window-bound setting."""
        if not self.source_message_id or not self.statement or not setting_source:
            raise ValueError("missing scoped statement")
        fields = [self.source_message_id, setting_source, self.category, self.statement]
        digest = sha256(json.dumps(fields).encode()).hexdigest()
        return replace(self, statement="", reference_digest=digest)

    def is_expired(self, now: datetime) -> bool:
        return self.expires_at is not None and self.expires_at <= as_utc(now)

    def to_dict(self) -> dict[str, Any]:
        return {
            "entry_id": self.entry_id,
            "actor_id": self.actor_id,
            "category": self.category,
            "statement": self.statement,
            "source": self.source,
            "visibility": self.visibility,
            "subject_id": self.subject_id,
            "created_at": self.created_at.isoformat(),
            "expires_at": self.expires_at.isoformat() if self.expires_at is not None else None,
            "superseded": self.superseded,
        }

    @classmethod
    def from_dict(cls, data: Mapping[str, Any]) -> SelfCanonEntry:
        # Only legacy entries omit the key. A malformed reference must not lift the visibility check.
        if "source_message_id" in data and data["source_message_id"] is None:
            raise ValueError("missing private reply reference")
        return cls(
            entry_id=str(data["entry_id"]),
            actor_id=str(data["actor_id"]),
            category=data["category"],
            statement=str(data["statement"]),
            source=data["source"],
            visibility=data["visibility"],
            subject_id=str(data["subject_id"]) if data.get("subject_id") is not None else None,
            created_at=as_utc(data["created_at"]),
            expires_at=as_utc(data["expires_at"]) if data.get("expires_at") is not None else None,
            superseded=bool(data.get("superseded", False)),
            source_message_id=data.get("source_message_id"),
            reference_digest=data.get("reference_digest"),
        )


class SelfCanonStore:
    """角色自述台账的本地原子 JSON 存储。"""

    def __init__(self, path: Path) -> None:
        raw = Path(path)
        self.path = raw / SELF_CANON_FILENAME if raw.is_dir() else raw

    def _read_entries_unlocked(self) -> list[SelfCanonEntry]:
        if not self.path.exists():
            return []
        try:
            raw = json.loads(self.path.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError):
            return []
        if not isinstance(raw, Mapping):
            return []
        items = raw.get("entries")
        if not isinstance(items, list):
            return []
        entries: list[SelfCanonEntry] = []
        for item in items:
            if not isinstance(item, Mapping):
                continue
            try:
                entries.append(SelfCanonEntry.from_dict(item))
            except (KeyError, TypeError, ValueError):
                continue
        return entries

    def _write_entries_unlocked(self, entries: Sequence[SelfCanonEntry]) -> None:
        payload = {
            "schema_version": SELF_CANON_SCHEMA_VERSION,
            "entries": [
                {**entry.to_dict(), "source_message_id": entry.source_message_id,
                 **({"reference_digest": entry.reference_digest} if entry.reference_digest else {})}
                if entry.source_message_id else entry.to_dict()
                for entry in entries
            ],
        }
        atomic_write_json(self.path, payload)

    def add_entry(self, entry: SelfCanonEntry) -> SelfCanonEntry:
        """同一发言重放时复用。同一短句出自不同回复时保留各自的依据。"""
        with lock_json(self.path):
            entries = self._read_entries_unlocked()
            target_norm = _normalize_statement(entry.statement)
            now = entry.created_at
            for existing in entries:
                if (
                    existing.actor_id == entry.actor_id
                    and not existing.superseded
                    and not existing.is_expired(now)
                    and existing.visibility == entry.visibility
                    and existing.subject_id == entry.subject_id
                    and existing.source_message_id == entry.source_message_id
                    and existing.reference_digest == entry.reference_digest
                    and _normalize_statement(existing.statement) == target_norm
                ):
                    return existing
            entries.append(entry)
            self._write_entries_unlocked(entries)
            return entry

    def list_active(
        self,
        actor_id: str,
        *,
        subject_id: str | None = None,
        is_group: bool = False,
        now: datetime | None = None,
        limit: int | None = SELF_CANON_CONTEXT_LIMIT,
    ) -> list[SelfCanonEntry]:
        """列出当前活跃的自述记录；群聊绝不泄露 ``subject_private`` 条目。"""
        if limit is not None and limit <= 0:
            return []
        current_time = as_utc(now) if now is not None else datetime.now(UTC)
        with lock_json(self.path):
            entries = self._read_entries_unlocked()

        visible: list[tuple[int, SelfCanonEntry]] = []
        for idx, entry in enumerate(entries):
            if entry.actor_id != actor_id or entry.superseded or entry.is_expired(current_time):
                continue
            if is_group:
                if entry.visibility != "actor_public":
                    continue
            elif entry.visibility == "subject_private" and (
                subject_id is None or entry.subject_id != subject_id
            ):
                continue
            visible.append((idx, entry))

        visible.sort(key=lambda pair: (pair[1].created_at, pair[0]), reverse=True)
        return [entry for _, entry in visible[:limit]]

    def supersede_entry(self, entry_id: str) -> bool:
        """将指定自述条目标记为已取代（superseded）。"""
        with lock_json(self.path):
            entries = self._read_entries_unlocked()
            changed = False
            updated: list[SelfCanonEntry] = []
            for entry in entries:
                if entry.entry_id == entry_id and not entry.superseded:
                    updated.append(replace(entry, superseded=True))
                    changed = True
                else:
                    updated.append(entry)
            if changed:
                self._write_entries_unlocked(updated)
            return changed

    def purge_subject(self, subject_id: str) -> int:
        """物理清除指定 ``subject_id`` 关联的全部自述条目，返回删除条数。"""
        with lock_json(self.path):
            entries = self._read_entries_unlocked()
            kept = [entry for entry in entries if entry.subject_id != subject_id]
            removed = len(entries) - len(kept)
            if removed > 0:
                self._write_entries_unlocked(kept)
            return removed


def extract_self_statements(
    reply_text: str,
    *,
    actor_id: str,
    subject_id: str | None,
    is_group: bool,
) -> list[SelfCanonEntry]:
    """从角色回复中确定性抽取低误报的第一人称自述事实。"""
    text = reply_text.strip()
    if not text:
        return []

    visibility: SelfCanonVisibility = (
        "actor_public" if (is_group or subject_id is None) else "subject_private"
    )
    scoped_subject = None if visibility == "actor_public" else subject_id
    now = datetime.now(UTC)

    results: list[SelfCanonEntry] = []
    seen_normalized: set[str] = set()

    for raw_sentence in _SENTENCE_SPLIT_RE.split(text):
        sentence = raw_sentence.strip()
        if not sentence:
            continue
        if _QUESTION_RE.search(sentence) or _HYPOTHETICAL_RE.search(sentence):
            continue

        for raw_clause in _CLAUSE_SPLIT_RE.split(sentence):
            clause = _TRAILING_PUNCT_RE.sub("", raw_clause.strip())
            if not clause or "我" not in clause:
                continue
            if _QUESTION_RE.search(clause) or _HYPOTHETICAL_RE.search(clause):
                continue
            if _OTHER_SPEAKER_RE.search(clause):
                continue

            for category, pattern in _EXTRACTION_RULES:
                match = pattern.search(clause)
                if match is None:
                    continue
                # 排除“我们...”多人主语，避免把群聊共识误记为角色个人事实。
                start = match.start()
                if clause[start : start + 2] == "我们":
                    continue
                if start > 0 and clause[start - 1] in ("你", "他", "她", "它", "跟", "和", "问", "让", "叫"):
                    continue

                statement = _TRAILING_PUNCT_RE.sub("", match.group(0).strip())
                norm = _normalize_statement(statement)
                if len(norm) < 4 or norm in seen_normalized:
                    break
                seen_normalized.add(norm)
                results.append(
                    SelfCanonEntry(
                        entry_id=f"sc_{uuid4().hex[:12]}",
                        actor_id=actor_id,
                        category=category,
                        statement=statement,
                        source="reply",
                        visibility=visibility,
                        subject_id=scoped_subject,
                        created_at=now,
                    )
                )
                break

    return results


def _has_any(text: str, keywords: Sequence[str]) -> bool:
    return any(keyword in text for keyword in keywords)


def _detect_meal_slot(text: str) -> str | None:
    for slot_name, keywords in _MEAL_SLOTS:
        if any(kw in text for kw in keywords):
            return slot_name
    return None


def _extract_food_items(text: str) -> set[str]:
    foods: set[str] = set()
    for match in _FOOD_RE.finditer(text):
        item = match.group(1).strip()
        if item and item not in _GENERIC_FOOD_WORDS:
            foods.add(item)
    return foods


def reconcile_with_agenda(
    entries: Sequence[SelfCanonEntry],
    agenda_summary: str,
) -> list[str]:
    """将活跃自述台账与当前日程摘要对账，返回简明矛盾提示列表。"""
    agenda = agenda_summary.strip()
    if not agenda or not entries:
        return []

    agenda_indoor = _has_any(agenda, _INDOOR_REST_KEYWORDS)
    agenda_outdoor = _has_any(agenda, _OUTDOOR_KEYWORDS)
    agenda_work = _has_any(agenda, _WORK_BUSY_KEYWORDS)
    agenda_leisure = _has_any(agenda, _LEISURE_SLEEP_KEYWORDS)
    agenda_meal_slot = _detect_meal_slot(agenda)
    agenda_foods = _extract_food_items(agenda)
    agenda_skip_meal = _has_any(agenda, _SKIP_MEAL_KEYWORDS)

    warnings: list[str] = []
    seen: set[str] = set()

    def _add_warning(msg: str) -> None:
        if msg not in seen:
            seen.add(msg)
            warnings.append(msg)

    for entry in entries:
        if entry.superseded:
            continue
        stmt = entry.statement

        if entry.category in ("activity", "plan"):
            stmt_indoor = _has_any(stmt, _INDOOR_REST_KEYWORDS)
            stmt_outdoor = _has_any(stmt, _OUTDOOR_KEYWORDS)
            if stmt_indoor and not stmt_outdoor and agenda_outdoor and not agenda_indoor:
                _add_warning(f"自述「{stmt}」与当前日程「{agenda}」的室内/外出状态冲突")
                continue
            if stmt_outdoor and not stmt_indoor and agenda_indoor and not agenda_outdoor:
                _add_warning(f"自述「{stmt}」与当前日程「{agenda}」的外出/居家状态冲突")
                continue

            stmt_work = _has_any(stmt, _WORK_BUSY_KEYWORDS)
            stmt_leisure = _has_any(stmt, _LEISURE_SLEEP_KEYWORDS)
            if stmt_work and not stmt_leisure and agenda_leisure and not agenda_work:
                _add_warning(f"自述「{stmt}」与当前日程「{agenda}」的忙碌/休息状态冲突")
            elif stmt_leisure and not stmt_work and agenda_work and not agenda_leisure:
                _add_warning(f"自述「{stmt}」与当前日程「{agenda}」的休息/工作状态冲突")

        if entry.category == "meal":
            stmt_slot = _detect_meal_slot(stmt)
            stmt_foods = _extract_food_items(stmt)
            if agenda_skip_meal and (stmt_slot is not None or stmt_foods):
                _add_warning(f"自述「{stmt}」与当前日程「{agenda}」的进餐安排冲突")
                continue
            if stmt_slot is not None and agenda_meal_slot == stmt_slot:
                if stmt_foods and agenda_foods and stmt_foods.isdisjoint(agenda_foods):
                    _add_warning(f"自述「{stmt}」与当前日程「{agenda}」的{stmt_slot}餐食冲突")
                else:
                    _add_warning(f"自述「{stmt}」与当前日程「{agenda}」的{stmt_slot}安排重复")
                continue
            if stmt_foods and agenda_foods and stmt_foods.isdisjoint(agenda_foods):
                _add_warning(f"自述「{stmt}」与当前日程「{agenda}」的餐食内容冲突")

    return warnings


def render_self_canon_hint(entries: Sequence[SelfCanonEntry]) -> str:
    """将活跃自述台账渲染为简明自然的第一人称提醒；无条目时返回空字符串。"""
    active = [entry for entry in entries if not entry.superseded]
    if not active:
        return ""
    lines = ["我最近提过关于自己的事："]
    for entry in active:
        lines.append(f"- {entry.statement}")
    return "\n".join(lines)
