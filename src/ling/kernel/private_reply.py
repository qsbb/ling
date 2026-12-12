"""同一窗口里，区分来得及合并的新消息和已经确认发出的内容。"""
from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime

from sqlalchemy import update
from sqlalchemy.ext.asyncio import AsyncSession

from ling.contracts.v1 import TurnState
from ling.domains.attention.tickets import ClaimedTicket, followup_for
from ling.domains.conversation.service import ConversationService
from ling.infra.models import Message


@dataclass
class TicketResume:
    """本次认领的可见输入及其处境。只在本轮协调器和入站桥之间传递。"""

    message_ids: tuple[str, ...]
    claim: ClaimedTicket
    note: str = ""
    followup_id: str | None = None
    followup_due_at: datetime | None = None
    confirmed: str = ""

    async def interrupted(
        self, session: AsyncSession, *, window_id: str, subject_id: str, turn_id: str,
        confirmed: str = "",
    ) -> bool:
        next_batch = await followup_for(
            session, self.claim, window_id=window_id, subject_id=subject_id, merge=not confirmed,
        )
        if next_batch is None:
            return False

        # 待发内容不留在对话中。已发部分保留原回执，下一轮只接新消息。
        actor = update(Message).where(
            Message.turn_id == turn_id, Message.window_id == window_id, Message.role == "actor",
            Message.delivery_confirmed_at.is_(None),
        )
        conversation = ConversationService(session, actor_id=next_batch.actor_id)
        if confirmed:
            await session.execute(actor.values(text=confirmed))
            await conversation.confirm_reply_delivery(turn_id, window_id=window_id)
        else:
            await session.execute(actor.values(text="", state=TurnState.stopped.value))
            await conversation.set_turn_state(turn_id, TurnState.stopped)
            await session.execute(update(Message).where(
                Message.id.in_(self.message_ids), Message.window_id == window_id, Message.role == "user",
            ).values(handled_as="deferred", handled_reason="收到补充，和下一条一起看", turn_id=None))
        self.followup_id = next_batch.id
        self.followup_due_at = next_batch.due_at
        self.confirmed = confirmed
        return True
