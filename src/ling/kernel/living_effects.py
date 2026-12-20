"""Queue only references and derive local effects from the committed originals."""

from __future__ import annotations

import json
import logging
from hashlib import sha256
from pathlib import Path

from sqlalchemy import select
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.ext.asyncio import AsyncSession

from ling.domains.persona.living_state import LIVING_STATE_FILENAME
from ling.domains.relationship.strata import STRATA_FILENAME, SharedSymbol, StrataStore
from ling.domains.world.open_loops import OPEN_LOOPS_FILENAME, OpenLoop, OpenLoopStore
from ling.infra import db
from ling.infra.memory_privacy import active_message, open_purge_exists
from ling.infra.models import (
    ActorEvent,
    MemoryPurgeTombstone,
    Message,
    OutboxEvent,
    Subject,
    Window,
    utcnow,
)
from ling.kernel.living_hooks import (
    MENTION_POLICIES_FILENAME,
    LivingEffect,
    is_mention_feedback,
    mentioned_memories,
    run_post_turn_metabolism,
)
from ling.kernel.visibility import is_group_visibility

logger = logging.getLogger(__name__)
TOPIC = "living.project"


def _digest(*parts: object) -> str:
    return sha256(json.dumps(parts, ensure_ascii=False).encode()).hexdigest()


def _binding(window: Window) -> str:
    return _digest(
        window.actor_id, window.subject_id, window.channel, window.visibility, window.origin_status,
        window.origin_instance_id, window.connector_window_ref, window.platform_identity,
    )


async def _enqueue(
    session: AsyncSession, key: str, window: Window, subject_id: str, generation: int, **facts: object,
) -> str:
    await session.execute(insert(OutboxEvent).values(
        id=key, topic=TOPIC, subject_id=subject_id, forget_generation=generation,
        payload={"effect_id": key, "window_id": window.id, "binding": _binding(window), **facts},
    ).on_conflict_do_nothing(index_elements=[OutboxEvent.id]))
    return key


async def queue_incoming(
    session: AsyncSession, *, window_id: str, subject_id: str, message_id: str,
) -> str | None:
    """Join the caller's transaction. A retry or a merged ticket retains the original key."""
    window = await session.get(Window, window_id)
    if not window or window.archived or window.visibility not in {"subject_private", "group_scope"}:
        return None
    if not is_group_visibility(window.visibility) and window.subject_id != subject_id:
        return None
    if await _source(session, window, subject_id, message_id) is None:
        return None
    generation = await session.scalar(select(Subject.forget_generation).where(
        Subject.id == subject_id, ~open_purge_exists(subject_id),
    ))
    if generation is None:
        return None
    return await _enqueue(
        session, _digest("incoming", message_id), window, subject_id, generation, incoming_id=message_id,
    )


async def _source(
    session: AsyncSession, window: Window, subject_id: str, message_id: str,
) -> Message | None:
    forgotten = select(MemoryPurgeTombstone.id).where(
        MemoryPurgeTombstone.subject_id == subject_id, MemoryPurgeTombstone.requested_at >= Message.created_at,
    ).correlate(Message).exists()
    return await session.scalar(select(Message).where(
        Message.id == message_id, Message.window_id == window.id, Message.role == "user",
        Message.sender_subject_id == subject_id, Message.recovery_record_only.is_(False),
        active_message(), ~forgotten,
    ).with_for_update())


async def _feedback(
    session: AsyncSession, window: Window, source: Message, subject_id: str,
) -> tuple[str, ...]:
    if not is_mention_feedback(source.text) or is_group_visibility(window.visibility):
        return ()
    previous = await session.scalar(select(ActorEvent).where(
        ActorEvent.actor_id == window.actor_id, ActorEvent.window_id == window.id,
        ActorEvent.type == "turn.completed", ActorEvent.occurred_at <= source.created_at,
    ).order_by(ActorEvent.revision.desc()).limit(1))
    if not previous or previous.subject_id != subject_id or not previous.causation_id:
        return ()
    keys = previous.payload.get("recalled_keys")
    if not isinstance(keys, list) or previous.payload.get("suppressed") is True:
        return ()
    return await mentioned_memories(
        session, subject_id=subject_id, window_id=window.id, turn_id=previous.causation_id,
        feedback=source.text, recalled=[key for key in keys if isinstance(key, str)],
    )


async def _acknowledged(session: AsyncSession, data_dir: Path) -> frozenset[str]:
    """Prune only receipts whose transaction is known to have finished."""
    keys: set[str] = set()
    for name in (LIVING_STATE_FILENAME, STRATA_FILENAME, MENTION_POLICIES_FILENAME):
        try:
            payload = json.loads((data_dir / name).read_text(encoding="utf-8"))
        except FileNotFoundError:
            continue
        keys.update(payload.get("effect_keys", []))
    if not keys:
        return frozenset()
    return frozenset(await session.scalars(select(OutboxEvent.id).where(
        OutboxEvent.id.in_(keys), OutboxEvent.topic == TOPIC,
        OutboxEvent.state.in_(("done", "cancelled")) | OutboxEvent.payload["applied"].as_boolean().is_(True),
    )))


async def _group_sources(
    session: AsyncSession, window: Window, subject_id: str, data_dir: Path,
) -> frozenset[str]:
    if not is_group_visibility(window.visibility):
        return frozenset()
    symbols = StrataStore(data_dir / STRATA_FILENAME).list_symbols(subject_id)
    loops = OpenLoopStore(data_dir / OPEN_LOOPS_FILENAME).list_loops()
    items: list[OpenLoop | SharedSymbol] = [*symbols, *loops]
    refs = {
        ref.removeprefix("message:") for item in items
        if item.subject_id == subject_id and item.visibility == "group_scope" for ref in item.source_event_ids
    }
    if not refs:
        return frozenset()
    return frozenset(await session.scalars(select(Message.id).where(
        Message.window_id == window.id, Message.id.in_(refs), active_message(),
        Message.recovery_record_only.is_(False), ~open_purge_exists(Message.sender_subject_id),
    )))


async def _apply(
    session: AsyncSession, job: OutboxEvent, window: Window, subject_id: str, data_dir: Path,
) -> None:
    message_id = job.payload["incoming_id"]
    source = await _source(session, window, subject_id, message_id)
    if source is None:
        return
    effect = LivingEffect(
        job.id, await _acknowledged(session, data_dir), message_id, incoming=True,
        group_sources=await _group_sources(session, window, subject_id, data_dir),
    )
    result = await run_post_turn_metabolism(
        session=session, data_dir=data_dir, actor_id=window.actor_id, subject_id=subject_id,
        user_text=source.text, reply_text="", is_group=is_group_visibility(window.visibility),
        purge_open=False, turn_id=source.turn_id, allow_subjective_writes=False,
        recalled_keys=await _feedback(session, window, source, subject_id), effect=effect,
    )
    if result.errors:
        raise RuntimeError("incomplete living effects")


async def project_effects(effect_id: str, *, data_dir: Path, claimed: bool) -> None:
    """Acknowledge only after all file updates. The worker owns its own lease acknowledgement."""
    async with db.session_scope() as session:
        subject_id = await session.scalar(select(OutboxEvent.subject_id).where(
            OutboxEvent.id == effect_id, OutboxEvent.topic == TOPIC,
        ))
        if not subject_id:
            return
        # Purge locks the subject before cancelling pending jobs. Take locks in that order.
        generation = await session.scalar(select(Subject.forget_generation).where(
            Subject.id == subject_id, ~open_purge_exists(subject_id),
        ).with_for_update())
        job = await session.get(OutboxEvent, effect_id, with_for_update=True)
        if (not job or job.topic != TOPIC or job.subject_id != subject_id
                or job.state != ("in_flight" if claimed else "pending")):
            return
        packet = job.payload
        if packet.get("applied") is not True and packet.get("effect_id") == job.id:
            window = await session.get(Window, packet["window_id"])
            if (window and not window.archived and not window.contact_unavailable
                    and _binding(window) == packet["binding"] and generation == job.forget_generation):
                await _apply(session, job, window, subject_id, data_dir)
            job.payload = {**packet, "applied": True}
        if not claimed:
            job.state, job.processed_at = "done", utcnow()


async def flush_effects(effect_id: str | None, *, data_dir: Path) -> None:
    """Best-effort immediate visibility. Failed work remains pending for the worker."""
    if effect_id is None:
        return
    try:
        await project_effects(effect_id, data_dir=data_dir, claimed=False)
    except Exception as exc:
        logger.warning("生活状态等待后台核对 type=%s", type(exc).__name__)
