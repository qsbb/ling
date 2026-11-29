"""角色的情绪惯性、社交电量与近期沉迷。"""

from __future__ import annotations

import json
from dataclasses import asdict, dataclass, field, replace
from datetime import UTC, datetime
from pathlib import Path

from ling.infra.json_store import as_utc, atomic_write_json, lock_json

LIVING_STATE_FILENAME = "living_state.json"
BASE_VALENCE = 0.2
BASE_AROUSAL = 0.3
_STIMULUS_WEIGHT = 0.35


def _timestamp() -> str:
    return datetime.now(UTC).isoformat()


@dataclass
class CurrentObsession:
    topic: str
    started_at: str
    expires_at: str
    enthusiasm: float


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
        return LivingPersonaState(**data)

    def get(self, actor_id: str) -> LivingPersonaState | None:
        if not self.path.exists():
            return None
        with lock_json(self.path):
            return self._load(actor_id)

    def save(self, state: LivingPersonaState) -> None:
        with lock_json(self.path):
            atomic_write_json(self.path, asdict(state))

    def update(self, actor_id: str, **changes) -> LivingPersonaState:
        with lock_json(self.path):
            state = self._load(actor_id) or LivingPersonaState(actor_id=actor_id)
            if changes:
                state = replace(state, **changes, updated_at=_timestamp())
                atomic_write_json(self.path, asdict(state))
            return state


def _clamp(value: float, minimum: float = 0.0, maximum: float = 1.0) -> float:
    return max(minimum, min(value, maximum))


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
        lines.append("此刻有点累，说话可以更简短随性。")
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
