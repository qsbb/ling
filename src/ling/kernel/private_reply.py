"""同一窗口里，区分来得及合并的新消息和已经确认发出的内容。"""
from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime

from sqlalchemy import update
from sqlalchemy.ext.asyncio import AsyncSession

from ling.domains.attention.tickets import ClaimedTicket, followup_for
from ling.domains.conversation.service import (
    ConversationService,
    ReplyReceiptTarget,
    visible_to_model,
)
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
    single_received_at: datetime | None = None

    async def interrupted(
        self, session: AsyncSession, *, subject_id: str, target: ReplyReceiptTarget,
        confirmed: str = "",
    ) -> bool:
        window_id = target.window_id
        next_batch = await followup_for(
            session, self.claim, window_id=window_id, subject_id=subject_id, merge=not confirmed,
            visible=visible_to_model(),
        )
        if next_batch is None:
            return False

        # 待发内容不留在对话中。已发部分保留原回执，下一轮只接新消息。
        conversation = ConversationService(session, actor_id=next_batch.actor_id)
        await conversation.retain_confirmed_reply(target, confirmed=confirmed)
        if not confirmed:
            await session.execute(update(Message).where(
                Message.id.in_(self.message_ids), Message.window_id == window_id, Message.role == "user",
            ).values(handled_as="deferred", handled_reason="收到补充，和下一条一起看", turn_id=None))
        self.followup_id = next_batch.id
        self.followup_due_at = next_batch.due_at
        self.confirmed = confirmed
        return True
