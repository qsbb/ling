"""Request-local correlation shared by outbox defaults and event producers."""

from contextvars import ContextVar
from typing import Any

diagnostic_scope: ContextVar[dict[str, Any] | None] = ContextVar("diagnostic_scope", default=None)


def current() -> dict[str, Any]:
    return dict(diagnostic_scope.get() or {})


def current_trace() -> str | None:
    return current().get("trace_id")


def current_operation() -> str | None:
    return current().get("operation_id")
