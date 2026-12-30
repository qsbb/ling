"""同一窗口里，区分来得及合并的新消息和已经确认发出的内容。"""
from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime

from sqlalchemy import or_, select, update
from sqlalchemy.ext.asyncio import AsyncSession

from ling.contracts.v1 import TurnState
from ling.domains.attention.tickets import ClaimedTicket, followup_for
from ling.domains.conversation.service import (
    ConversationService,
    ReplyReceiptTarget,
    visible_to_model,
)
from ling.infra.models import Message, Turn, TurnControlRow


class TicketClaimLost(Exception):
    """本次私聊处理权已失效，不能更新新一轮的处理状态。"""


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
    previous_turn_id: str | None = None

    async def previous_input(
        self, session: AsyncSession, *, window_id: str, subject_id: str, client_turn_id: str,
    ) -> Message | None:
        """只有同一封信已经采用的原件才能沿用选择及未发出的正文。"""
        if self.claim.generation <= 1:
            return None
        source = await session.scalar(
            select(Message).join(Turn, Turn.id == Message.turn_id).where(
                Message.id == self.message_ids[-1], Message.window_id == window_id,
                Message.role == "user", Message.sender_subject_id == subject_id,
                or_(Message.handled_as == "replied", (Message.handled_as == "failed") & (Turn.state == "completed")),
                Message.retracted_at.is_(None), visible_to_model(),
                Turn.window_id == window_id, Turn.client_turn_id == client_turn_id[:128],
            )
        )
        if source:
            self.previous_turn_id = source.turn_id
        return source

    async def recover_generation(
        self, session: AsyncSession, conversation: ConversationService, turn: Turn,
    ) -> None:
        """接手未写完的生成。递增尝试号，使旧生成不能提交到同一轮。"""
        if turn.id != self.previous_turn_id or turn.state != TurnState.streaming:
            return
        await session.refresh(turn, with_for_update=True)
        if turn.state != TurnState.streaming or await conversation.has_nonrepeatable_action(turn.id):
            return
        stop = await session.get(TurnControlRow, (turn.id, turn.attempt))
        if stop and stop.stop_requested_at:
            await self.require_current(session)
            await conversation.set_turn_state(turn.id, TurnState.stopped)
            await conversation.correct_handled_for_turn(turn.id, outcome="stopped", reason="轮次已停止")
            await session.delete(stop)
            return
        if await session.scalar(select(Message.id).where(
            Message.turn_id == turn.id, Message.attempt == turn.attempt, Message.role == "actor",
        ).limit(1)):
            return
        await self.require_current(session)
        await conversation.set_turn_state(turn.id, TurnState.stopped)
        await conversation.bump_attempt(turn.id, expected_attempt=turn.attempt)

    async def require_current(self, session: AsyncSession) -> None:
        # 主动并入补充消息时，原票据已在本事务内交还。
        if (not self.followup_id or self.confirmed) and not await self.claim.current(session):
            raise TicketClaimLost

    async def interrupted(
        self, session: AsyncSession, *, subject_id: str, target: ReplyReceiptTarget,
        confirmed: str = "",
    ) -> bool:
        if not await self.claim.current(session):
            return True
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
