"""Queue only references and derive local effects from the committed originals."""

from __future__ import annotations

import json
import logging
from hashlib import sha256
from pathlib import Path

from sqlalchemy import select
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.ext.asyncio import AsyncSession

from ling.domains.conversation.service import completed_actor_message, delivered_reply
from ling.domains.persona.living_state import LIVING_STATE_FILENAME
from ling.domains.proactive.unsent_drafts import (
    UNSENT_DRAFTS_FILENAME,
    DraftSelection,
    UnsentDraftStore,
)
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
    Turn,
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


async def input_ids(
    session: AsyncSession, *, window_id: str, turn_id: str, subject_id: str, extra: tuple[str, ...] = (),
) -> tuple[str, ...]:
    """A deferred reply refers back to the original message, never to the continuation instruction."""
    from ling.infra.models import DeferredReply

    source_turn = turn_id
    turn = await session.get(Turn, turn_id)
    if (turn and turn.window_id == window_id and turn.client_turn_id.startswith("deferred:")
            and not await session.scalar(select(Message.id).filter_by(turn_id=turn_id, role="user").limit(1))):
        deferred = await session.get(DeferredReply, turn.client_turn_id.removeprefix("deferred:"))
        if (not deferred or deferred.window_id != window_id or deferred.subject_id != subject_id
                or deferred.state not in {"claimed", "delivered"}):
            return ()
        source_turn = deferred.source_turn_id
    return tuple(await session.scalars(select(Message.id).where(
        Message.window_id == window_id, Message.role == "user", Message.sender_subject_id == subject_id,
        (Message.turn_id == source_turn) | Message.id.in_(extra),
    ).order_by(Message.sequence)))


async def queue_result(
    session: AsyncSession, *, event_id: str, window: Window, subject_id: str, turn_id: str, attempt: int,
    generation: int | None, source_ids: tuple[str, ...], message_id: str | None, draft: DraftSelection | None,
    allow_self: bool,
) -> str | None:
    if generation is None or not source_ids or (draft is None and not message_id):
        return None
    version = None
    if draft and draft.subject_id == subject_id and not is_group_visibility(window.visibility):
        version = [draft.draft_id, draft.created_at.isoformat()]
    return await _enqueue(
        session, _digest("reply", turn_id, attempt), window, subject_id, generation,
        event_id=event_id, turn_id=turn_id, attempt=attempt, source_ids=list(source_ids),
        message_id=message_id, draft=version, allow_self=allow_self,
    )


def _record_draft(data_dir: Path, subject_id: str, packet: dict, text: str) -> None:
    version = packet.get("draft")
    if version is None:
        return
    store = UnsentDraftStore(data_dir / UNSENT_DRAFTS_FILENAME)
    for row in store.list_drafts(subject_id=subject_id, include_mentioned=True):
        if [row.draft_id, row.created_at.isoformat()] == version:
            store.record_outcome(
                subject_id=subject_id, draft=row.selection(), turn_id=packet["turn_id"],
                attempt=packet["attempt"], reply_text=text,
            )


async def _reply(
    session: AsyncSession, job: OutboxEvent, window: Window, subject_id: str, data_dir: Path,
) -> None:
    packet = job.payload
    attempt = packet["attempt"]
    turn = await session.get(Turn, packet["turn_id"], with_for_update=True)
    if (not turn or turn.window_id != window.id or turn.state != "completed"
            or type(attempt) is not int or turn.attempt != attempt):
        return
    event = await session.get(ActorEvent, packet["event_id"])
    if (not event or event.type != "turn.completed" or event.actor_id != window.actor_id
            or event.causation_id != turn.id or event.subject_id != subject_id or event.window_id != window.id
            or (event.valid_until and event.valid_until <= utcnow())):
        return
    facts = event.payload
    message_id = packet["message_id"]
    if (facts.get("turn_id") != turn.id or facts.get("window_id") != window.id
            or type(facts.get("attempt")) is not int or facts["attempt"] != attempt
            or facts.get("suppressed") is not False or facts.get("staged") is not False
            or "message_id" not in facts or facts["message_id"] != message_id):
        return
    for key in packet["source_ids"]:
        if await _source(session, window, subject_id, key) is None:
            return
    if not message_id:
        _record_draft(data_dir, subject_id, packet, "")
        return
    reply = await session.scalar(select(Message).where(
        Message.id == message_id, Message.window_id == window.id, Message.turn_id == turn.id,
        Message.attempt == attempt, Message.recovery_record_only.is_(False), Message.recall_attempted_at.is_(None),
        active_message(), delivered_reply(), completed_actor_message(),
    ).with_for_update())
    if not reply:
        return
    _record_draft(data_dir, subject_id, packet, reply.text)
    result = await run_post_turn_metabolism(
        session=session, data_dir=data_dir, actor_id=window.actor_id, subject_id=subject_id,
        user_text="", reply_text=reply.text, is_group=False,
        purge_open=False, turn_id=turn.id, allow_subjective_writes=packet["allow_self"] is True,
        effect=LivingEffect(job.id, await _acknowledged(session, data_dir), message_id, incoming=False),
    )
    if result.errors:
        raise RuntimeError("incomplete reply effects")


async def _apply(
    session: AsyncSession, job: OutboxEvent, window: Window, subject_id: str, data_dir: Path,
) -> None:
    if "incoming_id" not in job.payload:
        await _reply(session, job, window, subject_id, data_dir)
        return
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
