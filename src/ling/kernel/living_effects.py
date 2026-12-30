"""Queue only references and derive local effects from the committed originals."""

from __future__ import annotations

import json
import logging
from collections.abc import Collection
from contextlib import suppress
from dataclasses import dataclass, field
from datetime import datetime
from graphlib import CycleError, TopologicalSorter
from hashlib import sha256
from pathlib import Path
from zoneinfo import ZoneInfo

from sqlalchemy import String, Text, and_, any_, func, literal, select, true
from sqlalchemy.dialects.postgresql import ARRAY, insert
from sqlalchemy.ext.asyncio import AsyncSession

from ling.domains.agenda.timeline import resolve_plan_timezone
from ling.domains.audience import AudienceSnapshot
from ling.domains.awareness.service import AwarenessService
from ling.domains.conversation.service import (
    ReplyReceiptTarget,
    completed_actor_message,
    context_sources_available,
    delivered_reply,
)
from ling.domains.persona.current import dialogue_persona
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
    ConversationAttemptSnapshot,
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
    remember_self_statements,
    run_post_turn_metabolism,
)
from ling.kernel.living_receipts import confirmed_segments
from ling.kernel.relationship_setting import Background, background, shared_private_route
from ling.kernel.visibility import is_group_visibility

logger = logging.getLogger(__name__)
TOPIC = "living.project"
ORIGIN_PREFIX = "speech_origin:"
SHARE_PREFIX = "speech_share:"
AWARENESS_PREFIX = "awareness:"


def _digest(*parts: object) -> str:
    return sha256(json.dumps(parts, ensure_ascii=False).encode()).hexdigest()


def _binding(window: Window) -> str:
    return _digest(
        window.actor_id, window.subject_id, window.channel, window.visibility, window.origin_status,
        window.origin_instance_id, window.connector_window_ref, window.platform_identity,
        *((window.platform_reference,) if window.channel != "web" else ()),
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
    zone, _ = await resolve_plan_timezone(session)
    return await _enqueue(
        session, _digest("incoming", message_id), window, subject_id, generation,
        incoming_id=message_id, source_timezone=zone,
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


@dataclass(frozen=True, slots=True)
class SpokenText:
    text: str = field(repr=False)
    at: datetime
    persona_revision: int | None
    source_ids: tuple[str, ...]
    revision: str
    setting_source: str | None = field(default=None, repr=False)
    share: str | None = field(default=None, repr=False)
    parents: tuple[str, ...] = field(default=(), repr=False)

    def origins(self, message_id: str) -> tuple[str, ...]:
        receipt = f"{ORIGIN_PREFIX}{message_id}:{self.revision}"
        return (receipt, *((f"{SHARE_PREFIX}{self.share}",) if self.share else ()),
                *(ref for ref in self.parents if ref.startswith(SHARE_PREFIX)))


def origin_ids(refs: set[str]) -> set[str]:
    return {ref.removeprefix(ORIGIN_PREFIX).partition(":")[0] for ref in refs if ref.startswith(ORIGIN_PREFIX)}


def shared_scope(refs: Collection[str]) -> str | None:
    """A private index stores only a lookup key for replies dependent on shared routes."""
    return ",".join(sorted(ref for ref in refs if ref.startswith((SHARE_PREFIX, AWARENESS_PREFIX)))) or None


async def _checked_awareness(
    session: AsyncSession, audience: AudienceSnapshot | None, refs: set[str],
) -> set[str]:
    requested = {ref for ref in refs if ref.startswith(AWARENESS_PREFIX)}
    if (not requested or not audience or audience.window_visibility != "subject_private"
            or not audience.allows_awareness() or not audience.cross_device_granted):
        return set()
    current = await AwarenessService(session).current_receipts(audience.subject_id, audience.window_id)
    return requested & current


async def speech_dependencies(
    session: AsyncSession, *, message_ids: set[str] | None = None, window_id: str | None = None,
    after: int = 0, recursive: bool = False,
) -> set[str]:
    """Find only the retained receipt references, without reading the dialogue text."""
    rows = select(func.unnest(Message.context_sources).label("ref")).where(
        Message.role == "actor", Message.context_sources.is_not(None),
    )
    if message_ids is not None and recursive:
        # Follow only direct quotation edges. UNION visits each message once
        # even if several replies quote it, or stale data contains a cycle.
        roots = select(
            func.unnest(literal(list(message_ids), type_=ARRAY(Text))).label("id"),
        ).cte(recursive=True)
        links = func.unnest(Message.context_sources).table_valued("ref").render_derived()
        chain = roots.union(
            select(func.split_part(links.c.ref, ":", 2)).select_from(roots).join(
                Message, Message.id == roots.c.id,
            ).join(links, true()).where(Message.role == "actor", links.c.ref.startswith(ORIGIN_PREFIX, autoescape=True)),
        )
        rows = rows.where(Message.id.in_(select(chain.c.id)))
    elif message_ids is not None:
        rows = rows.where(Message.id == any_(literal(list(message_ids), type_=ARRAY(String))))
    elif window_id:
        rows = rows.where(Message.window_id == window_id, Message.sequence > after)
    else:
        return set()
    refs = rows.subquery().c.ref
    return set(await session.scalars(select(refs).where(
        refs.startswith(ORIGIN_PREFIX, autoescape=True) | refs.startswith(SHARE_PREFIX, autoescape=True)
        | refs.startswith(AWARENESS_PREFIX, autoescape=True),
    ).distinct()))


async def verified_origins(
    session: AsyncSession, *, refs: set[str], actor_id: str, audience: AudienceSnapshot,
    setting: Background | None, persona_id: str | None = None,
) -> set[str]:
    if not origin_ids(refs) or audience.window_visibility != "subject_private" or not audience.allows_long_term_memory():
        return set()
    if persona_id is None:
        persona_id, _ = await dialogue_persona(session, audience.window_id)
    originals = await visible_statements(
        session, actor_id=actor_id, subject_id=audience.subject_id, message_ids=origin_ids(refs),
        persona_id=persona_id, setting=setting, audience=audience,
    )
    return refs & {ref for key, word in originals.items() for ref in word.origins(key)}


async def visible_statements(
    session: AsyncSession, *, actor_id: str, subject_id: str, message_ids: set[str], persona_id: str,
    setting: Background | None = None, audience: AudienceSnapshot | None = None,
    examined: dict[str, SpokenText | None] | None = None,
) -> dict[str, SpokenText]:
    """Check the exact originals recorded for each private reply, including merged inputs."""
    # The references are candidates only. Check the entire chain in one batch.
    parents = await speech_dependencies(session, message_ids=message_ids, recursive=True)
    facts = await _checked_awareness(session, audience, parents)
    candidates = message_ids | origin_ids(parents)
    if examined is not None:
        # Within a single history read, later pages can reuse negative results
        # too. Never retain these decisions for another request or delivery.
        examined.update(dict.fromkeys(candidates))
    forgotten = select(MemoryPurgeTombstone.id).where(
        MemoryPurgeTombstone.subject_id == subject_id, MemoryPurgeTombstone.requested_at >= Message.created_at,
    ).correlate(Message).exists()
    attempt = ConversationAttemptSnapshot
    replies = (await session.execute(select(
        Message, Window, attempt.persona_revision,
    ).join_from(Message, Window, Window.id == Message.window_id).outerjoin_from(
        Message, attempt, and_(attempt.turn_id == Message.turn_id, attempt.attempt == Message.attempt),
    ).where(
        Message.output_modality == "text", (attempt.persona_id.is_(None) | (attempt.persona_id == persona_id)),
        Message.id == any_(literal(list(candidates), type_=ARRAY(String))), Message.recovery_record_only.is_(False),
        Message.recall_attempted_at.is_(None), active_message(), delivered_reply(),
        completed_actor_message(
            setting_source=setting.source if setting else None, speech_origins=parents,
            checked_awareness=(audience.window_id, facts) if audience and facts else None,
        ),
        Window.visibility == "subject_private", Window.actor_id == actor_id, Window.subject_id == subject_id,
        Window.archived.is_(False), Window.contact_unavailable_reason.is_(None),
        ~forgotten, ~open_purge_exists(subject_id),
    ).execution_options(populate_existing=True))).all()
    shares: dict[str, str | None] = {}
    if audience:
        target = await session.get(Window, audience.window_id, populate_existing=True)
        if (not target or target.actor_id != actor_id or audience.subject_id != subject_id
                or target.subject_id != subject_id or target.visibility != "subject_private"
                or target.archived or target.contact_unavailable or not audience.allows_long_term_memory()):
            return {}
        for _, source, _ in replies:
            if source.id == target.id or source.id in shares:
                continue
            if not audience.private and source.channel == target.channel == "web":
                continue
            shares[source.id] = await shared_private_route(session, source, target, audience)
    by_key = {
        _digest("reply", reply.turn_id, reply.attempt): (reply, window, version)
        for reply, window, version in replies if reply.turn_id and shares.get(window.id, "") is not None and (
            not setting or window.id == setting.window_id or setting.source not in (reply.context_sources or [])
        )
    }
    if not by_key:
        return {}
    # A deleted input leaves no row to reject. Require every original stable ID
    # from the same transaction, never a substitute from the same turn or window.
    required: dict[str, set[tuple[str, str]]] = {}
    for key, packet, event in await session.execute(select(OutboxEvent.id, OutboxEvent.payload, ActorEvent).join_from(
        OutboxEvent, ActorEvent, ActorEvent.id == OutboxEvent.payload["event_id"].as_string(),
    ).join_from(
        OutboxEvent,
        Subject, Subject.id == OutboxEvent.subject_id,
    ).where(
        ActorEvent.actor_id == actor_id, ActorEvent.persona_id == persona_id, ActorEvent.subject_id == subject_id,
        OutboxEvent.id == any_(literal(list(by_key), type_=ARRAY(String))),
        OutboxEvent.topic == TOPIC, OutboxEvent.subject_id == subject_id,
        OutboxEvent.forget_generation == Subject.forget_generation, OutboxEvent.state != "cancelled",
    )):
        reply, window, _ = by_key[key]
        sources = packet.get("source_ids")
        if (event.causation_id == reply.turn_id and event.window_id == window.id
                and packet.get("message_id") == reply.id and packet.get("window_id") == window.id
                and packet.get("binding") == _binding(window) and isinstance(sources, list) and sources
                and all(isinstance(ref, str) and ref for ref in sources)):
            required[key] = {(window.id, ref) for ref in sources}
    if not required:
        return {}
    source_ids = {ref for pairs in required.values() for _, ref in pairs}
    available = set((await session.execute(select(Message.window_id, Message.id).where(
        Message.id == any_(literal(list(source_ids), type_=ARRAY(String))),
        Message.role == "user", Message.sender_subject_id == subject_id,
        Message.recovery_record_only.is_(False), active_message(), ~forgotten,
    ))).tuples().all())
    result: dict[str, SpokenText] = {}
    for key, ids in required.items():
        if not ids <= available:
            continue
        reply, window, version = by_key[key]
        text = reply.text
        if window.channel != "web":
            parts = await confirmed_segments(session, reply, window, subject_id, [ref for _, ref in ids])
            text = "\n".join(parts)
        if text:
            at = reply.delivery_confirmed_at or reply.created_at
            inputs = tuple(sorted(ref for _, ref in ids))
            inherited = tuple(sorted(
                ref for ref in reply.context_sources or () if ref.startswith((ORIGIN_PREFIX, SHARE_PREFIX, AWARENESS_PREFIX))
            ))
            result[reply.id] = SpokenText(
                text, at, version, inputs,
                _digest(key, actor_id, persona_id, subject_id, _binding(window), inputs, version,
                        at.isoformat(), text, sorted(reply.context_sources or ())),
                setting.source if setting and setting.source in (reply.context_sources or []) else None,
                shares.get(window.id), inherited,
            )
    graph = TopologicalSorter({key: origin_ids(set(word.parents)) for key, word in result.items()})
    # A cycle invalidates its dependants but not independent statements.
    with suppress(CycleError):
        graph.prepare()
    # Quoted messages form a graph. A fact is an independent leaf that has
    # already been checked against this recipient, never another quoted edge.
    actual = set(facts)
    visible = {}
    while batch := graph.get_ready():
        for key in batch:
            word = result.get(key)
            if word and actual.issuperset(word.parents):
                actual.update(word.origins(key))
                if examined is not None:
                    examined[key] = word
                if key in message_ids:
                    visible[key] = word
        graph.done(*batch)
    return visible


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
    allow_self: bool, staged: bool = False,
) -> str | None:
    if (generation is None or not source_ids or (draft is None and not message_id)
            or window.visibility not in {"subject_private", "group_scope"}):
        return None
    if not is_group_visibility(window.visibility) and window.subject_id != subject_id:
        return None
    version = None
    if draft and draft.subject_id == subject_id and not is_group_visibility(window.visibility):
        version = [draft.draft_id, draft.created_at.isoformat()]
    return await _enqueue(
        session, _digest("reply", turn_id, attempt), window, subject_id, generation,
        event_id=event_id, turn_id=turn_id, attempt=attempt, source_ids=list(source_ids),
        message_id=message_id, staged=staged, draft=version, allow_self=allow_self,
    )


async def queue_confirmed(session: AsyncSession, row: Message) -> None:
    await _queue_parts(session, row, statement_only=False)


async def queue_statement(session: AsyncSession, row: Message) -> str | None:
    """Only the existing private reflection path can approve a platform self-statement."""
    return await _queue_parts(session, row, statement_only=True)


async def _queue_parts(session: AsyncSession, row: Message, *, statement_only: bool) -> str | None:
    """Join the transaction that retained the confirmed prefix. No message text in the outbox."""
    if not row.turn_id or row.role != "actor":
        return None
    parent = await session.get(OutboxEvent, _digest("reply", row.turn_id, row.attempt))
    if (not parent or parent.topic != TOPIC or not parent.subject_id or parent.state == "cancelled"
            or parent.payload.get("message_id") != row.id or parent.payload.get("window_id") != row.window_id):
        return None
    window = await session.get(Window, row.window_id)
    if not window or parent.payload["binding"] != _binding(window):
        return None
    parts = await confirmed_segments(session, row, window, parent.subject_id, parent.payload["source_ids"])
    if statement_only:
        if not parts or window.visibility != "subject_private" or row.output_modality != "text":
            return None
        return await _enqueue(
            session, _digest("statement", row.id, len(parts)), window, parent.subject_id, parent.forget_generation,
            parent_id=parent.id, ordinal=len(parts), statement_only=True,
        )
    for index in range(1, len(parts) + 1):
        await _enqueue(
            session, _digest("segment", row.id, index), window, parent.subject_id, parent.forget_generation,
            parent_id=parent.id, ordinal=index,
        )
    return None


async def queue_for_target(session: AsyncSession, target: ReplyReceiptTarget) -> None:
    if not target.message_id:
        return
    await session.flush()
    row = await session.get(Message, target.message_id, populate_existing=True)
    if (row and row.turn_id == target.turn_id and row.window_id == target.window_id
            and row.attempt == target.attempt):
        await queue_confirmed(session, row)


async def queue_deferred(session: AsyncSession, turn_id: str) -> None:
    # A deferred turn has no new user message. Its own job must have reached 'delivered'.
    await session.flush()
    parent = await session.get(OutboxEvent, _digest("reply", turn_id, 1))
    if parent and parent.topic == TOPIC and parent.payload.get("message_id"):
        await queue_for_target(session, ReplyReceiptTarget(
            parent.payload["window_id"], turn_id, 1, parent.payload["message_id"],
        ))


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


async def _still_allowed(session: AsyncSession, turn: Turn, subject_id: str) -> bool:
    """A delayed file retry must respect a subsequent change in the publication or the persona."""
    from ling.infra.models import ConfigRevision
    from ling.kernel.reflection import legacy_writes_allowed
    from ling.models.registry import bootstrap_config
    from ling.settings.service import effective_from_payload

    live = await session.scalar(select(ConfigRevision).where(
        ConfigRevision.state == "published",
    ).order_by(ConfigRevision.revision.desc()).limit(1))
    config = effective_from_payload(
        live.payload, revision=live.revision, persona_default="", log_denials_default=True,
    ) if live else bootstrap_config()
    return await legacy_writes_allowed(session, turn.id, config, subject_id=subject_id)


async def _reply(
    session: AsyncSession, job: OutboxEvent, window: Window, subject_id: str, data_dir: Path,
) -> None:
    packet = job.payload
    ordinal = packet.get("ordinal")
    statement_only = packet.get("statement_only") is True
    kind = "statement" if statement_only else "segment"
    if ordinal is not None:
        if type(ordinal) is not int or ordinal < 1 or window.channel == "web":
            return
        parent = await session.get(OutboxEvent, packet["parent_id"])
        if (not parent or parent.topic != TOPIC or parent.subject_id != subject_id or parent.state == "cancelled"
                or parent.forget_generation != job.forget_generation or parent.payload.get("window_id") != window.id
                or parent.payload.get("binding") != _binding(window)
                or job.id != _digest(kind, parent.payload.get("message_id"), ordinal)):
            return
        packet = parent.payload
    attempt = packet["attempt"]
    turn = await session.get(Turn, packet["turn_id"], with_for_update={"nowait": True})
    if (not turn or turn.window_id != window.id or turn.state not in {"completed", "stopped"}
            or type(attempt) is not int or turn.attempt != attempt):
        return
    event = await session.get(ActorEvent, packet["event_id"])
    if (not event or event.type != f"turn.{turn.state}" or event.actor_id != window.actor_id
            or event.causation_id != turn.id or event.subject_id != subject_id or event.window_id != window.id
            or (event.valid_until and event.valid_until <= utcnow())):
        return
    facts = event.payload
    message_id = packet["message_id"]
    staged = packet.get("staged", False)
    if (facts.get("turn_id") != turn.id or facts.get("window_id") != window.id
            or type(facts.get("attempt")) is not int or facts["attempt"] != attempt
            or facts.get("suppressed") is not False or facts.get("staged") is not staged
            or "message_id" not in facts or facts["message_id"] != (None if staged else message_id)):
        return
    for key in packet["source_ids"]:
        if await _source(session, window, subject_id, key) is None:
            return
    if not message_id or (window.channel != "web" and ordinal is None):
        if turn.state != "completed":
            return
        if message_id and packet.get("draft") and not await session.scalar(select(Message.id).where(
            Message.id == message_id, Message.turn_id == turn.id, Message.window_id == window.id,
            Message.attempt == attempt, Message.recall_attempted_at.is_(None), completed_actor_message(),
        )):
            return
        _record_draft(data_dir, subject_id, packet, "")
        return
    group = is_group_visibility(window.visibility)
    stopped = turn.state == "stopped"
    original = select(Message).where(
        Message.id == message_id, Message.window_id == window.id, Message.turn_id == turn.id,
        Message.attempt == attempt, Message.recovery_record_only.is_(False), Message.recall_attempted_at.is_(None),
        active_message(include_confirmed_stops=stopped),
        delivered_reply() if window.channel == "web" else true(),
    ).with_for_update()
    origins: set[str] = set()
    awareness: set[str] = set()
    permission = None
    if window.visibility == "subject_private":
        refs = await speech_dependencies(session, message_ids={message_id})
        if refs:
            audience = await AudienceSnapshot.freeze(
                session, window_id=window.id, subject_id=subject_id, window_visibility=window.visibility,
            )
            awareness = await _checked_awareness(session, audience, refs)
            permission = await background(
                session, actor_id=window.actor_id, window_id=window.id, subject_id=subject_id,
                group=False, snapshot=audience,
            )
            origins = await verified_origins(
                session, refs=refs, actor_id=window.actor_id, audience=audience, setting=permission,
            )
    checked = (window.id, awareness) if awareness else None
    reply = await session.scalar(original.where(
        (context_sources_available(Message, speech_origins=origins) & delivered_reply()) if stopped
        else completed_actor_message(speech_origins=origins, checked_awareness=checked),
    ))
    scoped = None
    if (not reply and not stopped and window.visibility == "subject_private"
            and (statement_only or (window.channel == "web" and packet.get("allow_self") is True))):
        # A setting-bound answer can be revisited in this chat, but its text
        # must never enter the general post-turn effects or an unscoped note.
        scoped = permission or await background(
            session, actor_id=window.actor_id, window_id=window.id, subject_id=subject_id, group=False,
        )
        if scoped:
            bound = await session.scalar(original.where(completed_actor_message(
                setting_source=scoped.source, speech_origins=origins, checked_awareness=checked,
            )))
            if bound and scoped.source in (bound.context_sources or []):
                reply = bound
    if not reply:
        return
    text, prior_chars = reply.text, 0
    if ordinal is not None:
        parts = await confirmed_segments(session, reply, window, subject_id, packet["source_ids"])
        if ordinal > len(parts):
            return
        prior_chars = len("\n".join(parts[:ordinal - 1]))
        text = "\n".join(parts[:ordinal])
    if reply.output_modality == "voice":
        text = ""
    if statement_only or scoped or awareness:
        # A borrowed fact permits a scoped reference, never a new independent draft or note.
        confirmed = (statement_only and ordinal and reply.delivery_confirmed_at) or (
            window.channel == "web" and packet.get("allow_self") is True and not stopped
        )
        if confirmed and not group and text and await _still_allowed(session, turn, subject_id):
            remember_self_statements(
                data_dir=data_dir, reply_text=text, actor_id=window.actor_id, subject_id=subject_id,
                is_group=False, now=reply.delivery_confirmed_at or reply.created_at, source_message_id=reply.id,
                setting_source=scoped.source if scoped else shared_scope(origins | awareness),
            )
        return
    _record_draft(data_dir, subject_id, packet, text)
    result = await run_post_turn_metabolism(
        session=session, data_dir=data_dir, actor_id=window.actor_id, subject_id=subject_id,
        user_text="", reply_text=text, is_group=group, purge_open=False, turn_id=turn.id,
        allow_subjective_writes=(window.channel == "web" and not group and packet["allow_self"] is True
                                 and await _still_allowed(session, turn, subject_id)),
        effect=LivingEffect(
            job.id, await _acknowledged(session, data_dir), message_id, incoming=False,
            prior_chars=prior_chars, group_sources=await _group_sources(session, window, subject_id, data_dir),
            spoken_at=reply.delivery_confirmed_at or reply.created_at,
            statement_scope=shared_scope(origins),
        ),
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
    zone = job.payload.get("source_timezone") or (await resolve_plan_timezone(session))[0]
    effect = LivingEffect(
        job.id, await _acknowledged(session, data_dir), message_id, incoming=True,
        spoken_at=source.created_at, source_timezone=ZoneInfo(zone),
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
