"""One fresh native session per assignment. No implicit latest-session lookup."""

from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field

# The continuation queues bytes synchronously. Never hold a transaction for
# a protocol round trip, drain(), or process termination.
InputGate = Callable[[Callable[[], None]], Awaitable[bool]]


@dataclass(frozen=True)
class AgentRequest:
    operation: str
    task: str
    material: str
    on_local_stop: Callable[[], None] | None = field(default=None, repr=False, compare=False)
    release_input: InputGate | None = field(default=None, repr=False, compare=False)
