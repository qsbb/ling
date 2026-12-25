"""Only the owning activity, work attempt or owner session can construct the source."""

from dataclasses import dataclass
from datetime import datetime

from ling.contracts.computer_use import Check, Source


@dataclass(frozen=True, slots=True)
class ComputerRequest:
    source: Source
    request_id: str
    grant_id: str
    grant_revision: int
    goal: str
    check: Check
    binding: dict
    value: str | None = None
    until: datetime | None = None
