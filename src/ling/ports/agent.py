"""One fresh native session per assignment. No implicit latest-session lookup."""

from collections.abc import Callable
from dataclasses import dataclass, field


@dataclass(frozen=True)
class AgentRequest:
    operation: str
    task: str
    material: str
    on_local_stop: Callable[[], None] | None = field(default=None, repr=False, compare=False)
