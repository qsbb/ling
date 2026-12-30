"""Private model calls. Only validated conclusions can become durable state."""

from __future__ import annotations

from collections.abc import Awaitable, Callable
from contextvars import ContextVar
from dataclasses import dataclass
from datetime import datetime

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from ling.domains.persona.service import PersonaIdSnapshot, PersonaService
from ling.infra.models import (
    ConfigRevision,
    ConversationAttemptSnapshot,
    DialogueConfigGuard,
    OutboxEvent,
    Persona,
    Turn,
    utcnow,
)
from ling.kernel.behavior import request_behavior, transient_model_error
from ling.models.router import ModelRouter
from ling.ports.config import EffectiveConfig
from ling.ports.model import ModelErrorKind


class ReflectionFailure(Exception):
    """A classified failure, never a copy of model output or a query."""

    def __init__(self, reason: str, *, retryable: bool = False):
        self.retryable = retryable
        self.reason = reason
        super().__init__(reason)


async def request_reflection(
    router: ModelRouter, config: EffectiveConfig, *, prompt: str, observation: dict,
    recheck_authorization: Callable[[], Awaitable[None]] | None = None,
) -> dict:
    """Use one strict, tool-free request. A truncated answer is not a decision."""
    if config.reflection_mode not in {"follow", "explicit"}:
        raise ReflectionFailure(config.reflection_mode)

    failures: list[str] = []
    retryable: bool | None = None

    def model_error(kind: ModelErrorKind, retriable: bool) -> None:
        nonlocal retryable
        retryable = transient_model_error(kind, retriable)

    try:
        if recheck_authorization:
            # First provider choice can have no quota wait. Fence it here, then
            # use the existing router hook for any authorization gap inside it.
            await recheck_authorization()
        answer = await request_behavior(
            router, config, profile="reflection", prompt=prompt, observation=observation,
            require_stop=True, on_failure=failures.append, on_model_error=model_error,
            recheck_authorization=recheck_authorization,
        )
    except ReflectionFailure:
        raise
    except Exception:
        # In particular, don't propagate provider diagnostics containing raw input.
        raise ReflectionFailure("transport") from None
    if failures:
        raise ReflectionFailure(
            failures[0], retryable=failures[0] in {"invalid", "timeout"} if retryable is None else retryable,
        )
    return answer


async def reflection_persona(db: AsyncSession, persona_id: str | None, *, group: bool) -> str:
    """Apply the original audience even when the role revisits this in private."""
    if not persona_id:
        return ""
    persona = await PersonaService(db).get_or_none(PersonaIdSnapshot(persona_id))
    if not persona:
        return ""
    return persona.decision_context(audience="group" if group else "private", purpose="dialogue")


async def legacy_writes_allowed(
    db: AsyncSession, turn_id: str, cfg: EffectiveConfig | None, *, subject_id: str,
) -> bool:
    """Use the original Web or IM decision and fence writes against a newer publication."""
    from ling.domains.awareness.service import AwarenessService
    from ling.settings.window_policy import lock_dialogue_config

    if cfg is None or cfg.reflection_mode != "follow" or cfg.memory.max_injected_memories <= 0:
        return False
    await lock_dialogue_config(db)
    if not (await AwarenessService(db).policy(subject_id)).allows_long_term_memory:
        return False
    published = await db.scalar(select(ConfigRevision.revision).where(
        ConfigRevision.state == "published",
    ).order_by(ConfigRevision.revision.desc()).limit(1))
    if cfg.revision != (published or 0):
        return False
    turn = await db.get(Turn, turn_id)
    return bool(turn and await matches_attempt(db, turn, cfg))


async def matches_attempt(db: AsyncSession, turn: Turn, cfg: EffectiveConfig) -> bool:
    # A queued observation must not become a new opportunity after off -> on.
    original = await db.get(ConversationAttemptSnapshot, (turn.id, turn.attempt))
    if original is None:
        # Older connectors may not have stamped a revision. In that case the
        # current publication must predate the observation. This also catches
        # an off -> rollback cycle that republishes the same revision number.
        if turn.config_revision not in {0, cfg.revision}:
            return False
        if cfg.revision == 0:
            return True
        published = await db.scalar(select(ConfigRevision.published_at).where(
            ConfigRevision.state == "published", ConfigRevision.revision == cfg.revision,
        ))
        return bool(published and published <= turn.created_at)
    epoch = await db.scalar(select(DialogueConfigGuard.generation).where(DialogueConfigGuard.id == 1))
    if original.global_revision != cfg.revision or original.impact_epoch != (epoch or 0):
        return False
    if original.persona_id and original.persona_revision is not None:
        revision = await db.scalar(select(Persona.revision).where(Persona.id == original.persona_id))
        return (revision or 0) == original.persona_revision
    return True


@dataclass(frozen=True)
class Lease:
    event_id: str
    owner: str
    expires: datetime

    async def valid(self, db: AsyncSession, *, topic: str, lock: bool = True) -> bool:
        query = select(OutboxEvent.id).where(
            OutboxEvent.id == self.event_id, OutboxEvent.topic == topic,
            OutboxEvent.state == "in_flight", OutboxEvent.processed_by == self.owner,
            OutboxEvent.available_at == self.expires, OutboxEvent.available_at > utcnow(),
        )
        return bool(await db.scalar(query.with_for_update() if lock else query))


active_lease: ContextVar[Lease | None] = ContextVar("reflection_lease", default=None)
