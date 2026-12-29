"""Keep a character's impression separate from the participant's own clarification."""

from __future__ import annotations

import re
from collections.abc import Callable

from sqlalchemy import ColumnElement, literal, select
from sqlalchemy.ext.asyncio import AsyncSession

from ling.contracts.v1 import Origin
from ling.domains.relationship.preferences import blocks_topic, preference_scope, preferences
from ling.domains.relationship.service import RelationshipService
from ling.infra.models import Message, RelationshipEvent, RelationshipState, Window

_IMPRESSION = re.compile(r"我(?:刚才)?(?:以为|还以为|感觉|觉得)你(?:可能|有点|好像|是)?(?:难过|失落|不高兴|生气|很累|在忙)")
_CLARIFICATION = re.compile(r"^(?:其实)?我(?:刚才|当时)?(?:不是|没有|没在?).{1,16}[，,。\s]*(?:只是|是因为|我在)")
_PRESSURE = re.compile(
    r"(?:^|[，,。！!？?；;\n])\s*(?:请|麻烦)?(?:你们?)?(?:给我)?"
    r"(?:(?:赶紧|快点)(?!好起来|康复|恢复健康)|怎么还不|现在就去|还没做完吗)"
)


def interaction_kind(text: str) -> str | None:
    # 只标记用户自己的说明，不由一句话判定履约、违约或信任变化。
    from ling.domains.personal_facts import reported_speech

    statement = text.strip()
    if statement.endswith(("?", "？", "吗", "吗。")) or reported_speech(statement):
        return None
    return "clarification" if _CLARIFICATION.search(statement) else None


async def note_impression(
    session: AsyncSession, *, subject_id: str, window: Window, turn_id: str, reply: str,
) -> None:
    if window.visibility != "subject_private" or window.subject_id != subject_id:
        return
    # Only a first-person assertion can support an impression. Quoted,
    # negated and interrogative fragments cannot be inverted into one.
    match = _IMPRESSION.match(reply.strip())
    if not match:
        return
    rest = reply.strip()[match.end():].lstrip()
    if rest and (rest[0] not in "。！!.，," or re.match(r"[，,]\s*(?:吗|对吗|是吗|但|其实|不过|才怪)", rest)):
        return
    source = await session.scalar(select(Message).where(
        Message.window_id == window.id, Message.turn_id == turn_id, Message.role == "actor",
        Message.state == "completed", Message.memory_hidden_at.is_(None),
        Message.recalled_at.is_(None), Message.text == reply,
    ).order_by(Message.attempt.desc()).limit(1))
    if source is None:
        return
    await RelationshipService(session, actor_id=window.actor_id).record_event(
        subject_id=subject_id, kind="impression", origin=Origin.model_inference,
        source_event_ids=[f"message:{source.id}"], occurred_at=source.created_at,
        note=match.group(), turn_id=turn_id, apply_to_projection=False,
    )


async def latest_understanding(
    session: AsyncSession, *, subject_id: str, window: Window,
) -> tuple[str, str] | None:
    row = await latest_understanding_event(session, subject_id=subject_id, window=window)
    return (row.kind, row.note) if row and row.note is not None else None


async def latest_understanding_event(
    session: AsyncSession, *, subject_id: str, window: Window,
    source_available: Callable[[type[Message]], ColumnElement[bool]] | None = None,
) -> RelationshipEvent | None:
    if window.visibility != "subject_private" or window.subject_id != subject_id:
        return None
    item = (await session.execute(select(RelationshipEvent, Message.context_sources).join(
        Message, RelationshipEvent.source_event_ids[0].as_string() == (literal("message:") + Message.id),
    ).where(
        RelationshipEvent.actor_id == window.actor_id, RelationshipEvent.subject_id == subject_id,
        RelationshipEvent.kind.in_(("impression", "clarification")), RelationshipEvent.note.is_not(None),
        Message.window_id == window.id, Message.memory_hidden_at.is_(None), Message.retracted_at.is_(None),
        Message.recalled_at.is_(None), Message.recovery_record_only.is_(False), Message.state == "completed",
    ).order_by(Message.created_at.desc(), Message.sequence.desc()).limit(1).execution_options(populate_existing=True))).one_or_none()
    if not item:
        return None
    event, dependencies = item
    if dependencies:
        # An interpretation based on a borrowed reply may not become independent
        # evidence through the local conversation after its sources disappear.
        if source_available is None:
            return None
        mid = event.source_event_ids[0].removeprefix("message:")
        if not await session.scalar(select(Message.id).where(
            Message.id == mid, Message.window_id == window.id, source_available(Message),
        )):
            return None
    return event


def understanding_ref(window: Window, event: RelationshipEvent, endpoint_stamp: str) -> str:
    from ling.domains.private_continuity import digest

    return "private_view:" + digest(window.id, endpoint_stamp, event.id, event.kind, event.source_event_ids, event.note)


async def reply_boundaries(
    session: AsyncSession, *, window: Window, subject_id: str, proactive: bool = False,
) -> list[str]:
    out = [rule.text for rule in await preferences(
        session, actor_id=window.actor_id, subject_id=subject_id, scope=preference_scope(window),
        active_only=True,
    ) if rule.kind == "boundary" and (proactive or not rule.proactive_only)]
    if window.visibility != "group_scope" and window.subject_id == subject_id:
        legacy = await session.scalar(select(RelationshipState.boundaries).where(
            RelationshipState.actor_id == window.actor_id, RelationshipState.subject_id == subject_id,
        ))
        out += [item for item in legacy or [] if isinstance(item, str)]
    return out


def respect_boundaries(text: str, boundaries: list[str]) -> str:
    if not boundaries:
        return text
    topics = [topic for topic in boundaries if topic != "催促"]

    def blocked(sentence: str) -> bool:
        return blocks_topic(sentence, topics) or ("催促" in boundaries and bool(_PRESSURE.search(sentence)))

    if not blocked(text):
        return text
    sentences = re.split(r"(?<=[。！？!?\n])", text)
    kept = "".join(sentence for sentence in sentences if not blocked(sentence)).strip()
    return kept if kept and not blocked(kept) else ""
