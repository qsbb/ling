"""Inputs shared by agenda planning and the runtime."""

from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from datetime import datetime
from typing import Literal

REASON_SCHEDULE_CONTACT = "schedule_contact"


@dataclass(frozen=True)
class SlotWait:
    """An unconsumed local choice. It never authorizes executing an earlier answer."""

    reason: Literal["slot_busy", "slot_unavailable", "slot_no_decision", "slot_interrupted"]
    expires: datetime
    basis: str


@dataclass(frozen=True)
class PagePlanningScope:
    """A page request can only change time after ongoing rest, while authority remains valid."""

    available_at: datetime
    current: Callable[[datetime], Awaitable[bool]]
