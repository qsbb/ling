"""Inputs shared by agenda planning and the runtime."""

from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from datetime import datetime

REASON_SCHEDULE_CONTACT = "schedule_contact"


@dataclass(frozen=True)
class PagePlanningScope:
    """A page request can only change time after ongoing rest, while authority remains valid."""

    available_at: datetime
    current: Callable[[datetime], Awaitable[bool]]
