"""One content-free diagnostic per consolidation attempt, published after the transaction."""

from __future__ import annotations

import time
from dataclasses import dataclass, field

from ling.models.router import StreamOutcome
from ling.ops import diagnostics
from ling.ports.model import Usage


@dataclass
class GistAttempt:
    stage: str = "live"
    code: str = "stale"
    outcome: str = "skipped"
    count: int = 0
    started: float = field(default_factory=time.monotonic)
    calls: list[Usage | None] = field(default_factory=list)

    def begin(self, phase: str) -> None:
        self.calls.append(None)
        self.code = phase

    def observe(self, result: StreamOutcome) -> None:
        if result.usage is not None:
            self.calls[-1] = result.usage

    def failed(self, reason: str) -> None:
        self.code = {"timeout": "timeout", "error": "model_error", "invalid": "invalid_output"}.get(
            reason, "model_unavailable",
        )

    def complete(self, count: int, code: str) -> None:
        self.count, self.outcome, self.code = count, "succeeded", code

    def emit(self) -> None:
        known = [usage for usage in self.calls if usage is not None]
        diagnostics.record(
            "memory", "gist_consolidate", self.outcome, stage=self.stage, code=self.code,
            duration_ms=int(1000 * (time.monotonic() - self.started)), count=self.count, owner_only=True,
            model_requests=len(self.calls), usage_reports=len(known),
            prompt_tokens=sum(u.prompt_tokens for u in known) if known else None,
            completion_tokens=sum(u.completion_tokens for u in known) if known else None,
        )
