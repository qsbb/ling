"""Operational metadata for model calls. No prompt, output, tool argument or vendor error text."""

from __future__ import annotations

import asyncio
import logging
from collections.abc import AsyncIterator, Iterator, Sequence
from contextlib import asynccontextmanager, contextmanager
from contextvars import ContextVar
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from typing import Any

from sqlalchemy import delete, update

from ling.contracts.v1 import new_id
from ling.infra.db import independent_session_scope
from ling.infra.models import ModelCallEvidence, utcnow
from ling.ports.config import EffectiveConfig
from ling.ports.model import ModelTarget

logger = logging.getLogger(__name__)


@dataclass
class Calls:
    purpose: str
    endpoint: str | None = None
    rows: list[tuple[datetime, dict[str, Any]]] = field(default_factory=list)

    @property
    def attempted(self) -> int:
        """Count dispatched requests, including retries, tools and actual fallback calls."""
        return sum(
            1 for _, entry in self.rows for step in entry.get("attempts", ()) if step.get("called")
        )

    async def save(
        self, reference: str, *, sources: Sequence[str] = (), attempt: int | None = None,
    ) -> None:
        if not self.rows or not reference:
            return
        try:
            async with asyncio.timeout(1), independent_session_scope() as session:
                session.add_all([
                    ModelCallEvidence(
                        id=new_id("call"), reference=reference, kind=self.purpose, attempt=attempt,
                        sources=list(sources), created_at=at, data=row,
                    )
                    for at, row in self.rows
                ])
                await session.execute(delete(ModelCallEvidence).where(
                    ModelCallEvidence.created_at < utcnow() - timedelta(days=14),
                ))
        except Exception as exc:
            logger.warning("模型调用证据写入失败 type=%s", type(exc).__name__)


_active: ContextVar[Calls | None] = ContextVar("model_calls", default=None)


@contextmanager
def collect_calls(purpose: str, endpoint: str | None = None) -> Iterator[Calls]:
    """The server may only learn the turn/message ID after deciding whether to reply."""
    calls = Calls(purpose, endpoint)
    token = _active.set(calls)
    try:
        yield calls
    finally:
        _active.reset(token)


@asynccontextmanager
async def track_calls(
    purpose: str, reference: str, *, sources: Sequence[str] = (), attempt: int | None = None,
    endpoint: str | None = None,
) -> AsyncIterator[Calls]:
    with collect_calls(purpose, endpoint) as calls:
        try:
            yield calls
        finally:
            await calls.save(reference, sources=sources, attempt=attempt)


async def record_delivery(reference: str, state: str, *, attempt: int | None = None) -> None:
    """Only call after the corresponding transport reported a result."""
    try:
        async with asyncio.timeout(1), independent_session_scope() as session:
            await session.execute(update(ModelCallEvidence).where(
                ModelCallEvidence.reference == reference, ModelCallEvidence.attempt == attempt,
            ).values(delivery=state))
    except Exception as exc:
        logger.warning("模型调用投递证据写入失败 type=%s", type(exc).__name__)


def begin_call(config: EffectiveConfig, profile: str, *, policy: str | None) -> dict[str, Any]:
    context = _active.get()
    if context is None:
        return {}
    resolved = config.resolve_profile(profile)
    speech = profile == "dialogue.fast" and config.speech_endpoint is not None
    endpoint = config.speech_endpoint if speech else context.endpoint
    source = config.model_routing.choice(endpoint or "")[0] if speech and endpoint else None
    primary = resolved.provider_id or resolved.requested_provider_id
    model = resolved.model_id or resolved.requested_model_id
    evidence: dict[str, Any] = {
        "profile": profile, "revision": config.revision,
        "endpoint": endpoint or None, "source": source, "resolution": resolved.source.value,
        "follows": config.followed_profile(profile),
        "primary": {"provider_id": primary, "model_id": model} if primary and model else None,
        "policy": policy, "attempts": [], "result": "interrupted" if resolved.usable else "unavailable",
    }
    context.rows.append((utcnow(), evidence))
    return evidence


def candidate(evidence: dict[str, Any], target: ModelTarget) -> dict[str, Any]:
    step = {
        "provider_id": target.provider_id, "model_id": target.model_id, "fallback": target.fallback_used,
        "called": False, "result": "interrupted",
    }
    if "attempts" in evidence:
        evidence["attempts"].append(step)
    return step
