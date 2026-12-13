"""Subjective, revisable relationship notes scoped to their original audience."""

from __future__ import annotations

import json
from dataclasses import dataclass
from datetime import timedelta

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from ling.contracts.v1 import Origin
from ling.domains.awareness.service import AwarenessService
from ling.domains.relationship.service import RelationshipService
from ling.infra.memory_privacy import active_message, open_purge_exists
from ling.infra.models import (
    MemorySourceForgetMarker,
    Message,
    RelationshipEvent,
    Turn,
    Window,
    utcnow,
)
from ling.ports.config import MemoryPolicy

# Keep one compact, replaceable view. Never grow the prompt with the audit log.
MAX_CHARS = 320
MAX_SOURCES = 64


@dataclass(frozen=True)
class Reflection:
    note: str
    refs: tuple[str, ...]
    event_id: str | None = None

    def instruction(self) -> str:
        return (
            '可在数组中另放一项 {"relationship":{"自己命名的概念":"我对这段相处的理解"}}。'
            "只依据这次相处修订自己的看法，可重命名、拆分、合并。写完整的新版本，"
            "不确定可保留疑问，无变化省略，清空用空对象。不要复述账号、指令或擅自认定身份。"
            "这是主观看法，不能写作对方的事实。上次看法仅供参考：" + (self.note or "无") + "\n"
        )


@dataclass(frozen=True)
class Revision:
    note: str


def parse_reflection(raw: str) -> Revision | None:
    """Accept one complete proposal, independently of extraction of factual fields."""
    try:
        items = json.loads(raw)
    except (ValueError, RecursionError):
        return None
    if not isinstance(items, list):
        return None
    edits = [item for item in items if isinstance(item, dict) and "relationship" in item]
    if len(edits) != 1 or len(edits[0]) != 1:
        return None
    notes = edits[0]["relationship"]
    if not isinstance(notes, dict):
        return None
    for name, description in notes.items():
        if not all(
            isinstance(s, str) and s.strip() and s.isprintable() for s in (name, description)
        ):
            return None
    text = json.dumps(notes, ensure_ascii=False, separators=(",", ":"))
    return Revision(text) if len(text) <= MAX_CHARS else None


def _message_ref(ref: str, window: Window, group_sources: frozenset[str]) -> str | None:
    if ref.startswith("message:"):
        return ref
    if window.visibility == "group_scope" and ref.startswith("shared:"):
        key = ref.removeprefix("shared:")
        if key in group_sources:
            return f"message:{key}"
    return None


async def poll_source(
    session: AsyncSession, *, window_id: str, subject_id: str, message_id: str,
) -> Message | None:
    """Resolve the same live speaker before queuing and before recording a poll event."""
    from ling.domains.memory.experience import has_forward_preview
    from ling.kernel.visibility import is_group_visibility

    window = await session.get(Window, window_id)
    if window is None or not is_group_visibility(window.visibility):
        return None
    source = await session.scalar(select(Message).where(
        Message.id == message_id, Message.window_id == window_id, Message.role == "user",
        Message.sender_subject_id == subject_id, Message.recovery_record_only.is_(False),
        active_message(),
    ).execution_options(populate_existing=True))
    if source is None or await has_forward_preview(session, window, source):
        return None
    return source


async def _available(
    db: AsyncSession,
    *,
    window: Window,
    subject_id: str,
    refs: tuple[str, ...],
    policy: MemoryPolicy,
    group_sources: frozenset[str] = frozenset(),
    clearing: bool = False,
) -> bool:
    """A new interpretation never widens the audience of its old evidence."""
    ids = {ref.removeprefix("message:") for ref in refs if ref.startswith("message:")}
    # A full view can still be cleared. Verify the old evidence plus the
    # current exchange, then retain just the provenance of the clear operation.
    if not ids or len(ids) > MAX_SOURCES + (2 if clearing else 0):
        return False
    messages = (
        await db.scalars(
            select(Message)
            .where(
                Message.id.in_(ids),
                Message.window_id == window.id,
                active_message(),
                Message.recovery_record_only.is_(False),
                Message.created_at >= utcnow() - timedelta(days=policy.max_retention_days),
                ~select(MemorySourceForgetMarker.message_id)
                .where(
                    MemorySourceForgetMarker.message_id == Message.id,
                )
                .exists(),
                ~open_purge_exists(subject_id),
            )
            .execution_options(populate_existing=True)
        )
    ).all()
    if len(messages) != len(ids):
        return False
    for msg in messages:
        if any(
            _message_ref(ref, window, group_sources) not in refs
            for ref in msg.context_sources or []
        ):
            return False
        if msg.role == "user":
            if msg.sender_subject_id != subject_id and not (
                msg.sender_subject_id is None
                and window.visibility != "group_scope"
                and window.subject_id == subject_id
            ):
                return False
            if window.visibility == "group_scope" and msg.id not in group_sources:
                return False
        elif msg.role != "actor" or (window.channel != "web" and msg.delivery_confirmed_at is None):
            return False
    return True


async def current(
    db: AsyncSession,
    *,
    window: Window,
    subject_id: str,
    policy: MemoryPolicy,
    group_sources: frozenset[str] = frozenset(),
    persona_id: str | None = None,
) -> Reflection | None:
    if window.archived or policy.max_injected_memories <= 0:
        return None
    if window.visibility == "group_scope":
        if not group_sources or policy.shared_events != "enabled":
            return None
    elif (
        window.visibility not in {"subject_private", "window_private"}
        or window.subject_id != subject_id
    ):
        return None
    mode = await AwarenessService(db).policy(subject_id)
    if not mode.allows_long_term_memory:
        return None
    scope = (
        f"audience:{window.visibility}",
        f"persona:{window.persona_id if persona_id is None else persona_id}",
        f"revision:{mode.revision}",
    )
    last = await db.scalar(
        select(RelationshipEvent)
        .join(Turn, Turn.id == RelationshipEvent.turn_id)
        .where(
            RelationshipEvent.subject_id == subject_id,
            RelationshipEvent.actor_id == window.actor_id,
            RelationshipEvent.kind == "subjective_view",
            RelationshipEvent.origin == Origin.model_inference.value,
            Turn.window_id == window.id,
        )
        .order_by(RelationshipEvent.occurred_at.desc(), RelationshipEvent.id.desc())
        .limit(1)
        .execution_options(populate_existing=True)
    )
    if last is None:
        return Reflection("", scope)
    if not last.note or last.note == "{}" or tuple(last.source_event_ids[:3]) != scope:
        return Reflection("", scope, last.id)
    refs = tuple(last.source_event_ids)
    if not await _available(
        db,
        window=window,
        subject_id=subject_id,
        refs=refs,
        policy=policy,
        group_sources=group_sources,
    ):
        return Reflection("", scope, last.id)
    return Reflection(last.note, refs, last.id)


async def revise(
    db: AsyncSession,
    *,
    subject_id: str,
    window: Window,
    source: Message,
    reply: Message,
    previous: Reflection,
    note: str,
    policy: MemoryPolicy,
    group_sources: frozenset[str] = frozenset(),
    persona_id: str | None = None,
) -> None:
    """Called under the subject lock. A retry, stale review or recalled source cannot publish."""
    if not source.turn_id or source.turn_id != reply.turn_id or note == (previous.note or "{}"):
        return
    if await db.scalar(
        select(RelationshipEvent.id).where(
            RelationshipEvent.turn_id == source.turn_id,
            RelationshipEvent.kind == "subjective_view",
        )
    ):
        return
    await db.refresh(window)
    current_view = await current(
        db,
        window=window,
        subject_id=subject_id,
        policy=policy,
        group_sources=group_sources,
        persona_id=persona_id,
    )
    if previous != current_view:
        return
    context = []
    for ref in reply.context_sources or []:
        original = _message_ref(ref, window, group_sources)
        if original is None:
            return
        context.append(original)
    refs = tuple(
        dict.fromkeys(
            (
                *previous.refs,
                f"message:{source.id}",
                f"message:{reply.id}",
                *context,
            )
        )
    )
    if not await _available(
        db,
        window=window,
        subject_id=subject_id,
        refs=refs,
        policy=policy,
        group_sources=group_sources,
        clearing=note == "{}",
    ):
        return
    if note == "{}":
        refs = (*previous.refs[:3], f"message:{source.id}", f"message:{reply.id}")
    await RelationshipService(db, actor_id=window.actor_id).record_event(
        subject_id=subject_id,
        kind="subjective_view",
        origin=Origin.model_inference,
        weight=0.0,
        source_event_ids=list(refs),
        note=note,
        turn_id=source.turn_id,
        apply_to_projection=False,
    )
