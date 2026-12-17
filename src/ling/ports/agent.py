"""One fresh native session per assignment. No implicit latest-session lookup."""
from dataclasses import dataclass


@dataclass(frozen=True)
class AgentRequest:
    operation: str
    task: str
    material: str
