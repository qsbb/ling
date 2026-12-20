"""Remove a turn from memory use without deleting its chat history."""

from datetime import datetime

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from ling.infra.models import Message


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
