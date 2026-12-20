"""Remove a turn from memory use without deleting its chat history."""

from datetime import datetime

from sqlalchemy import Select, delete, or_, select, update
from sqlalchemy.ext.asyncio import AsyncSession

from ling.infra.models import HandoffCapsuleRow, Message, PromptSnapshot, Window, WindowContext


async def hide_forget_command(
    session: AsyncSession, *, subject_id: str, window_id: str, turn_id: str, now: datetime,
) -> int | None:
    command = await session.scalar(select(Message).where(
        Message.turn_id == turn_id, Message.window_id == window_id,
        Message.role == "user", Message.sender_subject_id == subject_id,
        Message.retracted_at.is_(None),
    ).order_by(Message.sequence.desc()).limit(1).with_for_update())
    if command is None or command.memory_hidden_at is not None:
        return None
    command.memory_hidden_at = now
    return command.sequence


async def hide_turn(
    session: AsyncSession, *, window_id: str, turn_id: str, message_id: str, forgotten_at: datetime,
) -> None:
    await session.execute(update(Message).where(
        Message.window_id == window_id, or_(Message.turn_id == turn_id, Message.id == message_id),
    ).values(memory_hidden_at=forgotten_at))


def affected_windows(subject_id: str, window_id: str | None) -> Select[tuple[str]]:
    # Aggregate caches have no per-claim provenance. Include the source even for a shared window.
    return select(Window.id).where(or_(Window.subject_id == subject_id, Window.id == window_id))


async def clear_context(session: AsyncSession, windows: Select[tuple[str]]) -> None:
    await session.execute(delete(WindowContext).where(WindowContext.window_id.in_(windows)))
    await session.execute(delete(PromptSnapshot).where(PromptSnapshot.window_id.in_(windows)))


async def clear_handoffs(
    session: AsyncSession, *, subject_id: str, windows: Select[tuple[str]],
) -> None:
    await session.execute(delete(HandoffCapsuleRow).where(
        HandoffCapsuleRow.subject_id == subject_id,
        HandoffCapsuleRow.source_window_id.in_(windows),
    ))
