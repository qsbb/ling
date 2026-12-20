"""Resolve a source for its owner and withdraw its effects in the caller's transaction."""

from datetime import datetime

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from ling.domains.awareness import source_forget as awareness
from ling.domains.conversation import source_forget as conversation
from ling.domains.goals.service import (
    commitment_source_available,
    commitment_source_ref,
    forget_conversation_commitments,
)
from ling.domains.intent import source_forget as intent
from ling.domains.memory import forget_source as memory
from ling.domains.memory.astrbot_import import lock_archive_account
from ling.domains.memory.service import active_source
from ling.domains.proactive import source_forget as proactive
from ling.domains.relationship import source_forget as relationship
from ling.domains.work.service import forget_subject
from ling.infra.models import (
    CommitmentRow,
    MemoryEpisode,
    MemoryRow,
    Message,
    Subject,
    Window,
    utcnow,
)


async def forget_source(
    session: AsyncSession, *, subject_id: str, memory_id: str,
) -> bool:
    """Remove one source cluster. Independent messages remain eligible for learning."""
    await session.execute(select(Subject.id).where(Subject.id == subject_id).with_for_update())
    target = await session.scalar(select(MemoryRow).where(
        MemoryRow.id == memory_id, MemoryRow.subject_id == subject_id,
    ))
    if target is not None and target.import_key:
        owner_qq = (target.import_source or {}).get("owner_qq")
        if not isinstance(owner_qq, str) or not owner_qq:
            return False
        await lock_archive_account(session, owner_qq)
        if await session.scalar(select(MemoryRow.id).where(
            MemoryRow.id == memory_id, MemoryRow.subject_id == subject_id, active_source(MemoryRow),
        )) is None:
            return False
        await apply_import_forget(
            session, source_key=target.import_key, subject_id=subject_id, forgotten_at=utcnow(),
        )
        return True
    episode = None
    if target is None:
        episode = await session.scalar(select(MemoryEpisode).where(
            MemoryEpisode.id == memory_id, MemoryEpisode.subject_id == subject_id,
        ).with_for_update())
    record = target or episode
    if record is None:
        plan = await session.scalar(select(CommitmentRow).where(
            CommitmentRow.id == memory_id, CommitmentRow.subject_id == subject_id, commitment_source_available(),
        ))
        if plan is None:
            return False
        ref = commitment_source_ref(plan.source_event_ids)
        source = await session.get(Message, ref.removeprefix("message:")) if ref else None
        if source is None or source.window_id != plan.window_id or not source.turn_id:
            return False
        if source.role == "actor":
            anchors = list(await session.scalars(select(Message).where(
                Message.turn_id == source.turn_id, Message.window_id == source.window_id, Message.role == "user",
                Message.sender_subject_id == subject_id, Message.retracted_at.is_(None),
                Message.memory_hidden_at.is_(None),
            ).limit(2).with_for_update()))
            if len(anchors) != 1:
                return False
            source = anchors[0]
        await apply_source_forget(
            session, subject_id=subject_id, message_id=source.id,
            window_id=source.window_id, turn_id=source.turn_id or source.id, forgotten_at=utcnow(),
        )
        return True
    if not record.source_message_id:
        return False
    window_id = record.source_window_id if isinstance(record, MemoryRow) else record.window_id
    source = await session.get(Message, record.source_message_id, with_for_update=True)
    window = await session.get(Window, window_id) if window_id is not None else None
    if window is None or source is None or source.window_id != window.id:
        return False
    private_owner = window.subject_id == subject_id and window.visibility in {"subject_private", "window_private"}
    own_spoken = source.role == "user" and (
        source.sender_subject_id == subject_id
        or (source.sender_subject_id is None and private_owner)
    )
    own_reply = (
        source.role == "actor" and target is not None and target.slot == "pinned_message" and private_owner
    )
    if not (own_spoken or own_reply):
        return False

    await apply_source_forget(
        session, subject_id=subject_id, message_id=source.id,
        window_id=source.window_id, turn_id=source.turn_id or source.id, forgotten_at=utcnow(),
    )
    return True


async def forget_from_conversation(
    session: AsyncSession, *, request: memory.ForgetRequest,
    subject_id: str, window_id: str, turn_id: str,
) -> str | None:
    """Remove exactly one earlier source in the caller's private conversation."""
    window = await session.get(Window, window_id)
    if (
        window is None or window.subject_id != subject_id or window.archived
        or window.visibility not in {"subject_private", "window_private"}
    ):
        return None
    await session.execute(select(Subject.id).where(Subject.id == subject_id).with_for_update())
    now = utcnow()
    sequence = await conversation.hide_forget_command(
        session, subject_id=subject_id, window_id=window_id, turn_id=turn_id, now=now,
    )
    if sequence is None or (request.quote is None and request.slot is None):
        return None
    source = await memory.match_source(
        session, request=request, subject_id=subject_id, window_id=window_id, before_sequence=sequence,
    )
    if source is None:
        return None
    message_id, source_turn = source
    await apply_source_forget(
        session, subject_id=subject_id, message_id=message_id, window_id=window_id,
        turn_id=source_turn, forgotten_at=now,
    )
    return message_id


async def apply_import_forget(
    session: AsyncSession, *, source_key: str, subject_id: str, forgotten_at: datetime,
) -> None:
    owners = await memory.erase_import(
        session, source_key=source_key, subject_id=subject_id, forgotten_at=forgotten_at,
    )
    for owner_id in owners:
        await _clear_window_derivatives(session, owner_id)


async def apply_source_forget(
    session: AsyncSession, *, subject_id: str, message_id: str, window_id: str, turn_id: str,
    forgotten_at: datetime,
) -> None:
    """Apply a verified message marker and all invalidations in the existing transaction."""
    await memory.mark_source(
        session, subject_id=subject_id, message_id=message_id, window_id=window_id,
        turn_id=turn_id, forgotten_at=forgotten_at,
    )
    await forget_subject(session, subject_id, window_id=window_id, turn_id=turn_id)
    await forget_conversation_commitments(session, subject_id=subject_id, window_id=window_id, turn_id=turn_id)
    refs = (f"turn:{turn_id}", f"message:{message_id}")
    records = await memory.collect_records(
        session, subject_id=subject_id, message_id=message_id, turn_id=turn_id, refs=refs,
    )
    await conversation.hide_turn(
        session, window_id=window_id, turn_id=turn_id, message_id=message_id, forgotten_at=forgotten_at,
    )
    await memory.erase_records(
        session, subject_id=subject_id, message_id=message_id, turn_id=turn_id, records=records,
    )
    await relationship.remove_preference(session, subject_id=subject_id, message_id=message_id)
    intent_refs = await intent.withdraw_followups(
        session, subject_id=subject_id, window_id=window_id, message_id=message_id,
    )
    await proactive.reject_pending(
        session, subject_id=subject_id, intent_refs=intent_refs, memory_ids=records.assertions,
        dependent_ids=memory.dependent_records(subject_id=subject_id, previous_message_id=message_id),
    )
    await relationship.redact_notes(session, subject_id=subject_id, turn_id=turn_id, refs=refs)
    await awareness.remove_facts(session, subject_id=subject_id, refs=refs)
    await _clear_window_derivatives(session, subject_id, window_id)


async def _clear_window_derivatives(
    session: AsyncSession, subject_id: str, window_id: str | None = None,
) -> None:
    windows = conversation.affected_windows(subject_id, window_id)
    await conversation.clear_context(session, windows)
    await memory.clear_retrieval_logs(session, windows)
    await conversation.clear_handoffs(session, subject_id=subject_id, windows=windows)
