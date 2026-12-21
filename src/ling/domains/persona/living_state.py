"""角色的情绪惯性、社交电量与近期沉迷。"""

from __future__ import annotations

import json
import math
from collections.abc import Callable, Mapping
from dataclasses import asdict, dataclass, field, replace
from datetime import UTC, datetime
from pathlib import Path
from typing import Annotated, Any, Literal

from pydantic import Field

from ling.infra.json_store import as_utc, atomic_write_json, lock_json

LIVING_STATE_FILENAME = "living_state.json"
BASE_VALENCE = 0.2
BASE_AROUSAL = 0.3
_STIMULUS_WEIGHT = 0.35

# 社交电量：独处时朝「此刻的基线」指数恢复，连续对话时逐轮消耗且越聊越累。
DAY_BATTERY_BASELINE = 0.85
NIGHT_BATTERY_BASELINE = 0.5
BATTERY_RECOVERY_HALF_LIFE_HOURS = 3.0
RESTING_RECOVERY_HALF_LIFE_HOURS = 1.0
BATTERY_TURN_COST = 0.02
BATTERY_BURST_FATIGUE = 0.1
_BUSY_ACTIVITIES = frozenset({"work", "working", "busy", "工作", "加班"})
_RESTING_ACTIVITIES = frozenset({"rest", "resting", "sleep", "sleeping", "nap", "休息", "睡觉", "睡眠", "午睡", "发呆"})

# 每段关系的独立情绪：只有显式要求时才外溢到全局底色，而且要打折。
GLOBAL_SPILLOVER_DAMPING = 0.4
MAX_SUBJECT_MOODS = 200


def _timestamp() -> str:
    return datetime.now(UTC).isoformat()


@dataclass
class CurrentObsession:
    topic: str
    started_at: str
    expires_at: str
    enthusiasm: float


BatterySource = Literal["estimated", "owner", "unknown", "default"]
MoodSource = Literal[BatterySource, "self_assessment"]
_SOURCE_LABELS = {
    "estimated": "程序估算", "owner": "所有者设置", "unknown": "来源不明",
    "default": "默认值", "self_assessment": "角色自评",
}


@dataclass
class LivingPersonaState:
    actor_id: str
    valence: float = BASE_VALENCE
    arousal: float = BASE_AROUSAL
    mood_label: str = "平静"
    social_battery: float = 0.85
    current_obsessions: list[CurrentObsession] = field(default_factory=list)
    soft_catchphrases: list[str] = field(default_factory=list)
    updated_at: str = field(default_factory=_timestamp)
    # 每段关系独立的情绪层：{subject_id: {"valence", "arousal", "mood_label", "updated_at"}}。
    # 以主体 ID 为键，属于主体私有数据，API 响应里排除（exclude=True），
    # 否则任何成员读 /living/state 都能看到别人的 subject_id 与对其的情绪。
    # 旧 JSON 没有这个键时取空字典，读写都保持兼容。
    subject_moods: Annotated[dict[str, dict[str, float | str]], Field(exclude=True)] = field(
        default_factory=dict,
    )
    # An old file can contain either manual or calculated values. Do not guess.
    mood_source: MoodSource = "unknown"
    battery_source: BatterySource = "unknown"
    # Receipts stay with the increment until the outbox confirms it. Never expose them to a caller.
    effect_keys: Annotated[list[str], Field(exclude=True)] = field(default_factory=list, repr=False, compare=False)

    @classmethod
    def initial(cls, actor_id: str) -> LivingPersonaState:
        return cls(actor_id=actor_id, mood_source="default", battery_source="default")

    def observation(self) -> str:
        """Shared by both planners. Only actor-wide values enter this projection."""
        mood = self.mood_label.strip()[:40]
        parts = [f"心情（{_SOURCE_LABELS[self.mood_source]}）为{mood}"] if mood else []
        parts.append(f"社交电量（{_SOURCE_LABELS[self.battery_source]}）为 {self.social_battery:.2f}/1")
        return "，".join(parts) + "。"


@dataclass(frozen=True)
class SelfMoodAssessment:
    """主调用顺带产出的轻量结构化自评；有它时不再走关键词兜底。

    ``valence_delta`` / ``arousal_delta`` 是角色自己对本轮的感受变化，截断到 ``[-1, 1]``。
    ``affect_global=False`` 时只影响当前这段关系的情绪层；为 True 时才打折外溢到全局底色。
    ``relationship_friction`` / ``relationship_repair`` 为本轮的冒犯与真诚修复强度（``>= 0``）。
    """

    valence_delta: float
    arousal_delta: float
    mood_label: str | None = None
    affect_global: bool = False
    relationship_friction: float = 0.0
    relationship_repair: float = 0.0

    def __post_init__(self) -> None:
        object.__setattr__(self, "valence_delta", _clamp(_finite(self.valence_delta), -1.0))
        object.__setattr__(self, "arousal_delta", _clamp(_finite(self.arousal_delta), -1.0))
        label = (self.mood_label or "").strip()[:20]
        object.__setattr__(self, "mood_label", label or None)
        object.__setattr__(self, "relationship_friction", _clamp(_finite(self.relationship_friction), 0.0, 5.0))
        object.__setattr__(self, "relationship_repair", _clamp(_finite(self.relationship_repair), 0.0, 5.0))

    @classmethod
    def from_mapping(cls, data: Mapping[str, Any] | None) -> SelfMoodAssessment | None:
        """宽松解析模型产出的自评；缺必填字段或类型不对时返回 None（调用方退回兜底）。"""
        if not isinstance(data, Mapping):
            return None
        try:
            valence = data["valence_delta"]
            arousal = data["arousal_delta"]
            if isinstance(valence, bool) or isinstance(arousal, bool):
                return None
            label = data.get("mood_label")
            return cls(
                valence_delta=float(valence),
                arousal_delta=float(arousal),
                mood_label=label if isinstance(label, str) else None,
                affect_global=data.get("affect_global") is True,
                relationship_friction=float(data.get("relationship_friction") or 0.0),
                relationship_repair=float(data.get("relationship_repair") or 0.0),
            )
        except (KeyError, TypeError, ValueError):
            return None


class LivingStateStore:
    def __init__(self, path: Path) -> None:
        self.path = Path(path)

    def _load(self, actor_id: str) -> LivingPersonaState | None:
        try:
            data = json.loads(self.path.read_text(encoding="utf-8"))
        except FileNotFoundError:
            return None
        if data["actor_id"] != actor_id:
            return None
        data["current_obsessions"] = [CurrentObsession(**item) for item in data.get("current_obsessions", [])]
        raw_subject_moods = data.get("subject_moods")
        data["subject_moods"] = raw_subject_moods if isinstance(raw_subject_moods, dict) else {}
        return LivingPersonaState(**data)

    def get(self, actor_id: str) -> LivingPersonaState | None:
        if not self.path.exists():
            return None
        with lock_json(self.path):
            return self._load(actor_id)

    def save(self, state: LivingPersonaState) -> None:
        with lock_json(self.path):
            atomic_write_json(self.path, asdict(state))

    def apply_effect(
        self, actor_id: str, *, change: Callable[[LivingPersonaState | None], LivingPersonaState],
        claim: Callable[[list[str]], list[str] | None],
    ) -> bool:
        """Replace the value and its receipt together, under the same lock as owner edits."""
        with lock_json(self.path):
            state = self._load(actor_id)
            keys = claim(state.effect_keys if state else [])
            if keys is None:
                return False
            updated = replace(change(state), effect_keys=keys)
            atomic_write_json(self.path, asdict(updated))
            return True

    def update(self, actor_id: str, **changes) -> LivingPersonaState:
        with lock_json(self.path):
            state = self._load(actor_id) or LivingPersonaState.initial(actor_id)
            if changes:
                if "mood_label" in changes:
                    changes.setdefault("mood_source", "unknown")
                if "social_battery" in changes:
                    changes.setdefault("battery_source", "unknown")
                state = replace(state, **changes, updated_at=_timestamp())
                atomic_write_json(self.path, asdict(state))
            return state


def _clamp(value: float, minimum: float = 0.0, maximum: float = 1.0) -> float:
    return max(minimum, min(value, maximum))


def _finite(value: Any) -> float:
    """转成有限浮点；NaN/inf 视为 0，避免 NaN 经 _clamp 被悄悄夹成边界值。"""
    number = float(value)
    return number if math.isfinite(number) else 0.0


def apply_emotional_inertia(
    state: LivingPersonaState, *, delta_valence: float, delta_arousal: float,
    elapsed_hours: float, half_life_hours: float = 6.0,
) -> LivingPersonaState:
    if half_life_hours <= 0:
        raise ValueError("half_life_hours must be positive")
    decay = 0.5 ** (max(0.0, elapsed_hours) / half_life_hours)
    valence = BASE_VALENCE + (state.valence - BASE_VALENCE) * decay
    arousal = BASE_AROUSAL + (state.arousal - BASE_AROUSAL) * decay
    return replace(
        state,
        valence=_clamp(valence + _STIMULUS_WEIGHT * delta_valence, -1.0),
        arousal=_clamp(arousal + _STIMULUS_WEIGHT * delta_arousal),
        updated_at=_timestamp(),
    )


def _derive_subject_mood_label(valence: float, arousal: float) -> str:
    if valence >= 0.35:
        return "开心" if arousal >= 0.40 else "轻快"
    if valence <= -0.20:
        return "烦躁" if arousal >= 0.45 else "低落"
    return "平静"


def apply_subject_mood_inertia(
    state: LivingPersonaState,
    *,
    subject_id: str,
    delta_valence: float,
    delta_arousal: float,
    elapsed_hours: float,
    mood_label: str | None = None,
    affect_global: bool = False,
    half_life_hours: float = 6.0,
) -> LivingPersonaState:
    """只更新 ``subject_moods[subject_id]``，不污染其他主体；仅在 ``affect_global=True`` 时阻尼外溢到全局。"""
    if half_life_hours <= 0:
        raise ValueError("half_life_hours must be positive")
    sid = str(subject_id or "").strip()
    if not sid:
        if affect_global:
            return apply_emotional_inertia(
                state,
                delta_valence=delta_valence * GLOBAL_SPILLOVER_DAMPING,
                delta_arousal=delta_arousal * GLOBAL_SPILLOVER_DAMPING,
                elapsed_hours=elapsed_hours,
                half_life_hours=half_life_hours,
            )
        return state

    decay = 0.5 ** (max(0.0, _finite(elapsed_hours)) / half_life_hours)
    prev = state.subject_moods.get(sid)
    prev_valence = _finite(prev.get("valence", BASE_VALENCE)) if isinstance(prev, dict) else BASE_VALENCE
    prev_arousal = _finite(prev.get("arousal", BASE_AROUSAL)) if isinstance(prev, dict) else BASE_AROUSAL
    next_valence = _clamp(
        BASE_VALENCE + (prev_valence - BASE_VALENCE) * decay + _STIMULUS_WEIGHT * _finite(delta_valence),
        -1.0,
    )
    next_arousal = _clamp(
        BASE_AROUSAL + (prev_arousal - BASE_AROUSAL) * decay + _STIMULUS_WEIGHT * _finite(delta_arousal),
    )
    explicit_label = (mood_label or "").strip()[:20]
    if not explicit_label and isinstance(prev, dict) and prev.get("mood_source") == "self_assessment":
        explicit_label = str(prev.get("mood_label") or "")[:20]
    resolved_label = explicit_label or _derive_subject_mood_label(next_valence, next_arousal)
    now_iso = _timestamp()

    next_moods = {k: dict(v) for k, v in state.subject_moods.items() if isinstance(v, dict)}
    next_moods[sid] = {
        "valence": next_valence,
        "arousal": next_arousal,
        "mood_label": resolved_label,
        "mood_source": "self_assessment" if explicit_label else "estimated",
        "updated_at": now_iso,
    }
    if len(next_moods) > MAX_SUBJECT_MOODS:
        ordered = sorted(
            next_moods.items(),
            key=lambda entry: str(entry[1].get("updated_at") or ""),
        )
        for drop_key, _ in ordered[: len(next_moods) - MAX_SUBJECT_MOODS]:
            if drop_key != sid:
                next_moods.pop(drop_key, None)

    if affect_global:
        global_next = apply_emotional_inertia(
            state,
            delta_valence=_finite(delta_valence) * GLOBAL_SPILLOVER_DAMPING,
            delta_arousal=_finite(delta_arousal) * GLOBAL_SPILLOVER_DAMPING,
            elapsed_hours=elapsed_hours,
            half_life_hours=half_life_hours,
        )
        return replace(global_next, subject_moods=next_moods, updated_at=now_iso)
    return replace(state, subject_moods=next_moods, updated_at=now_iso)


def update_social_battery(
    current_battery: float,
    *,
    elapsed_hours: float,
    turns_in_burst: int = 1,
    already_charged: int = 0,
    local_hour: int = 14,
    current_activity: str | None = None,
) -> float:
    """有状态的社交电量模型：独处时向时段基线指数恢复，连续高密对话时累积疲劳消耗。"""
    battery = _clamp(_finite(current_battery))
    hour = local_hour % 24
    is_night = hour < 6 or hour >= 23
    activity = (current_activity or "").strip().casefold()

    baseline = NIGHT_BATTERY_BASELINE if is_night else DAY_BATTERY_BASELINE
    if activity in _BUSY_ACTIVITIES:
        baseline = max(0.25, baseline - 0.15)

    half_life = (
        RESTING_RECOVERY_HALF_LIFE_HOURS
        if activity in _RESTING_ACTIVITIES
        else BATTERY_RECOVERY_HALF_LIFE_HOURS
    )
    elapsed = max(0.0, _finite(elapsed_hours))
    decay = 0.5 ** (elapsed / half_life)
    recovered = baseline + (battery - baseline) * decay

    def drain(turns: int) -> float:
        return BATTERY_TURN_COST * turns + 0.005 * turns * max(0, turns - 1)

    turns = max(0, int(turns_in_burst))
    # Prior exchanges affect fatigue, but their cost is already in current_battery.
    paid = min(turns, max(0, int(already_charged)))
    return _clamp(recovered - (drain(turns) - drain(paid)))


def compute_social_battery(
    *, local_hour: int, recent_turns_1h: int, current_activity: str | None = None,
) -> float:
    hour = local_hour % 24
    night_cost = 0.35 if hour < 6 or hour >= 23 else 0.0
    activity = (current_activity or "").strip().casefold()
    activity_cost = 0.15 if activity in {"work", "working", "busy", "工作", "加班"} else 0.0
    return _clamp(0.85 - night_cost - 0.025 * max(0, recent_turns_1h) - activity_cost)


def render_living_state_hint(state: LivingPersonaState, *, now: datetime | None = None) -> str:
    current = as_utc(now or datetime.now(UTC))
    lines = []
    if state.social_battery < 0.35:
        lines.append(f"社交电量偏低（{_SOURCE_LABELS[state.battery_source]}）。")
    active = [
        item for item in state.current_obsessions
        if as_utc(item.started_at) <= current < as_utc(item.expires_at) and item.topic.strip()
    ]
    if active:
        topics = "、".join(item.topic.strip()[:80] for item in active[:3])
        lines.append(f"最近感兴趣的事（聊到时可以分享）：{topics}")
    phrases = [phrase.strip()[:40] for phrase in state.soft_catchphrases[:3] if phrase.strip()]
    if phrases:
        lines.append(f"偶尔顺口会说：{'、'.join(phrases)}")
    return "\n".join(lines)
