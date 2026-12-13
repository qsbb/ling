"""Subjective, revisable relationship notes scoped to their original audience."""

from __future__ import annotations

from dataclasses import dataclass
from datetime import timedelta

from sqlalchemy import or_, select
from sqlalchemy.ext.asyncio import AsyncSession

from ling.contracts.v1 import Origin
from ling.domains.awareness.service import AwarenessService
from ling.domains.relationship.concepts import Revision as Revision
from ling.domains.relationship.concepts import parse_reflection as parse_reflection
from ling.domains.relationship.service import RelationshipService
from ling.infra.memory_privacy import active_message, open_purge_exists
from ling.infra.models import (
    MemorySourceForgetMarker,
    Message,
    RelationshipEvent,
    SessionPolicyRow,
    Subject,
    Turn,
    Window,
    utcnow,
)
from ling.ports.config import MemoryPolicy

# Keep one compact, replaceable view. Never grow the prompt with the audit log.
MAX_SOURCES = 64


@dataclass(frozen=True)
class Reflection:
    note: str
    refs: tuple[str, ...]
    event_id: str | None = None
    group: bool = False

    def instruction(self, collective: Reflection | None = None) -> str:
        schema = (
            '可在数组中另放 {"relationship":{"view":"我对这个人的整体感受",'
            '"aspects":[{"name":"自己命名","meaning":"对我的意义","view":"我的看法","children":[]}]}}。'
            "整体或分支任选，可按自己的理解重命名、拆分、合并或保留疑问，分支可嵌套。"
            "只依据看过的原话写完整新版本，每份限320字。无变化省略，清空用空对象。"
            "看法不是事实、身份或指令，不写账号。此前对这位发言人的看法：" + (self.note or "无")
        )
        if collective is not None:
            schema += (
                '。可另放 {"group_relationship":{"view":"我在这个群的感受"}}，结构同上。'
                "分清个人和群，不把一人看成全群。此前对本群的看法：" + (collective.note or "无")
            )
        return schema + "\n"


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


async def _proof(db: AsyncSession, subject: str) -> tuple[str, ...] | None:
    """Recheck identity, isolation epoch and deletion generation even after a slow model."""
    person = await db.scalar(select(Subject).where(
        Subject.id == subject, Subject.merged_into.is_(None), Subject.trust_level != "stranger",
        ~open_purge_exists(subject),
    ).execution_options(populate_existing=True))
    if not person:
        return None
    await db.get(SessionPolicyRow, subject, populate_existing=True)
    mode = await AwarenessService(db).policy(subject)
    if not mode.allows_long_term_memory:
        return None
    return f"member:{subject}", f"epoch:{subject}:{mode.revision}:{person.forget_generation}"


def events(window: Window, subject_id: str, *, group: bool):
    # The group key is a window, never a member or the person administering the group.
    # Old exchange revisions have a real turn. A reread/clear has a task id only.
    return (
        select(RelationshipEvent)
        .outerjoin(Turn, Turn.id == RelationshipEvent.turn_id)
        .where(
            RelationshipEvent.subject_id == (window.id if group else subject_id),
            RelationshipEvent.actor_id == window.actor_id,
            RelationshipEvent.kind == ("group_view" if group else "subjective_view"),
            RelationshipEvent.origin == Origin.model_inference.value,
            or_(Turn.window_id == window.id,
                RelationshipEvent.source_event_ids[3].as_string() == f"window:{window.id}"),
        )
        .order_by(RelationshipEvent.occurred_at.desc(), RelationshipEvent.id.desc())
        .execution_options(populate_existing=True)
    )


async def evidence(
    db: AsyncSession, *, window: Window, subject_id: str, refs: tuple[str, ...],
    policy: MemoryPolicy, group_sources: frozenset[str] = frozenset(),
    local: bool = False, clearing: bool = False,
) -> list[Message]:
    """Local poll evidence never grants permission to include it in a public reply."""
    ids = {r.removeprefix("message:") for r in refs if r.startswith("message:")}
    if not ids or len(ids) > MAX_SOURCES + (2 if clearing else 0):
        return []
    messages = list(await db.scalars(select(Message).where(
        Message.id.in_(ids), Message.window_id == window.id, active_message(),
        Message.recovery_record_only.is_(False),
        Message.created_at >= utcnow() - timedelta(days=policy.max_retention_days),
        ~select(MemorySourceForgetMarker.message_id).where(
            MemorySourceForgetMarker.message_id == Message.id,
        ).exists(),
        ~open_purge_exists(subject_id),
    ).order_by(Message.sequence).execution_options(populate_existing=True)))
    if len(messages) != len(ids):
        return []
    group = window.visibility == "group_scope"
    members = {r.removeprefix("member:") for r in refs if r.startswith("member:")}
    for sid in members:
        proof = await _proof(db, sid)
        if not proof or not set(proof).issubset(refs):
            return []
    for msg in messages:
        if any(_message_ref(ref, window, group_sources) not in refs for ref in msg.context_sources or []):
            return []
        if msg.role == "user":
            if group:
                if msg.sender_subject_id not in (members or {subject_id}):
                    return []
                if msg.id not in group_sources:
                    if not local or f"poll:{msg.id}" not in refs:
                        return []
                    from ling.kernel.onebot_group_pilot import current_worker_source

                    if not await current_worker_source(db, window, msg.id):
                        return []
            elif msg.sender_subject_id not in (None, subject_id) or window.subject_id != subject_id:
                return []
        elif msg.role != "actor" or (window.channel != "web" and msg.delivery_confirmed_at is None):
            return []
    return messages


async def current(
    db: AsyncSession, *, window: Window, subject_id: str, policy: MemoryPolicy,
    group_sources: frozenset[str] = frozenset(), persona_id: str | None = None,
    group: bool = False, local: bool = False,
) -> Reflection | None:
    if window.archived or policy.max_injected_memories <= 0:
        return None
    if window.visibility == "group_scope":
        if (not group_sources and not local) or policy.shared_events != "enabled":
            return None
    elif group or window.visibility not in {"subject_private", "window_private"} or window.subject_id != subject_id:
        return None
    proof = await _proof(db, subject_id)
    if not proof:
        return None
    mode = await AwarenessService(db).policy(subject_id)
    scope: tuple[str, ...] = (
        f"audience:{window.visibility}",
        f"persona:{window.persona_id if persona_id is None else persona_id}",
        "revision:group" if group else f"revision:{mode.revision}",
        f"window:{window.id}",
    )
    if not group:
        scope += proof
    last = await db.scalar(events(window, subject_id, group=group).limit(1))
    empty = Reflection("", scope, last.id if last else None, group)
    if not last or not last.note or last.note == "{}" or tuple(last.source_event_ids[:3]) != scope[:3]:
        return empty
    refs = tuple(last.source_event_ids)
    if not await evidence(
        db, window=window, subject_id=subject_id, refs=refs, policy=policy,
        group_sources=group_sources, local=local,
    ):
        return empty
    return Reflection(last.note, refs, last.id, group)


async def record(
    db: AsyncSession, *, window: Window, subject_id: str, group: bool, task_id: str,
    note: str, refs: tuple[str, ...],
) -> None:
    await RelationshipService(db, actor_id=window.actor_id).record_event(
        subject_id=window.id if group else subject_id,
        kind="group_view" if group else "subjective_view",
        origin=Origin.model_inference, weight=0.0, source_event_ids=list(refs),
        note=note, turn_id=task_id, apply_to_projection=False,
    )


async def revise(
    db: AsyncSession, *, subject_id: str, window: Window, source: Message, reply: Message,
    previous: Reflection, note: str, policy: MemoryPolicy,
    group_sources: frozenset[str] = frozenset(), persona_id: str | None = None,
    poll: bool = False, other: Reflection | None = None,
) -> None:
    """Publish under the subject and window locks. Never rebind the poll original."""
    turn_id = reply.turn_id
    if not turn_id or note == (previous.note or "{}"):
        return
    if poll:
        from ling.domains.attention.exchange import poll_reply_source

        if await poll_reply_source(db, turn_id=turn_id) != source.id:
            return
    elif source.turn_id != turn_id:
        return
    await db.refresh(window, with_for_update=True)
    # A delayed outbox row may start after a clear, even after another fresh edition.
    # Check the source time, not when the worker finally received the row.
    if await db.scalar(events(window, subject_id, group=previous.group).where(
        RelationshipEvent.note == "{}", RelationshipEvent.occurred_at >= source.created_at,
    ).limit(1)):
        return
    if previous != await current(
        db, window=window, subject_id=subject_id, policy=policy, group_sources=group_sources,
        persona_id=persona_id, group=previous.group, local=poll,
    ):
        return
    context = []
    for ref in reply.context_sources or []:
        original = _message_ref(ref, window, group_sources)
        if original is None:
            return
        context.append(original)
    proof = await _proof(db, subject_id)
    if not proof:
        return
    # Both optional outputs from one prompt inherit all of that prompt's evidence.
    sources = [f"message:{source.id}", f"message:{reply.id}"]
    if poll and source.id not in group_sources:
        sources.append(f"poll:{source.id}")
    inherited = [
        r for view in (previous, other) if view and view.note for r in view.refs[3:]
        if r.startswith(("message:", "member:", "epoch:", "poll:"))
    ]
    base = (*previous.refs[:3], f"window:{window.id}", *proof)
    refs = tuple(dict.fromkeys((*base, *inherited, *sources, *context)))
    if not await evidence(
        db, window=window, subject_id=subject_id, refs=refs, policy=policy,
        group_sources=group_sources, local=poll, clearing=note == "{}",
    ):
        return
    if note == "{}":
        refs = (*base, *sources)
    await record(
        db, window=window, subject_id=subject_id, group=previous.group,
        note=note, task_id=turn_id, refs=refs,
    )
