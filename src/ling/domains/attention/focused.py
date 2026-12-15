"""Decisions and callbacks shared by the focused attention scheduler and its adapters."""

from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from datetime import datetime, timedelta
from typing import Literal

FOCUSED_PENDING = "qq_focused_participation_pending"
FOCUSED_PICKED = "qq_focused_participation_picked"
FOCUSED_OBSERVE_ONLY = "qq_focused_participation_passive"
FOCUSED_WATCH = "qq_focused_participation_watch"
FOCUSED_ACCOUNT_KEY = "qq_focused_group_sender"
FOCUSED_SOURCE_TTL = timedelta(minutes=2)
FOCUSED_REASONS = (FOCUSED_PENDING, FOCUSED_WATCH)


@dataclass(frozen=True)
class FocusedChoice:
    action: Literal["pass", "watch", "react", "speak"]
    message_id: str | None = None
    reason: str = ""
    model_calls: int = 1
    participation: str | None = None


@dataclass(frozen=True)
class FocusedReadiness:
    can_look: bool
    reason: str
    scene: str
    availability: str


ReadinessCheck = Callable[[datetime], Awaitable[FocusedReadiness]]
