"""Publish only the attempt whose transaction was confirmed."""

from __future__ import annotations

import asyncio
import logging
from collections.abc import AsyncIterator
from contextlib import AbstractAsyncContextManager, asynccontextmanager
from dataclasses import dataclass, field

from sqlalchemy import select, update
from sqlalchemy.ext.asyncio import AsyncSession

from ling.contracts.v1 import ErrorCode, TurnState
from ling.domains.conversation.service import ConversationService, ReplyReceiptTarget
from ling.infra import db
from ling.infra.models import ActorEvent, Message, Turn

logger = logging.getLogger(__name__)


@dataclass
class TurnStreamEvent:
    """SSE 事件的服务端表示。"""

    event: str
    data: dict[str, object] = field(default_factory=dict)


@dataclass
class TurnSettlement:
    """Deltas bypass this buffer. Deferred work and final replies require a commit."""

    target: ReplyReceiptTarget
    queue: asyncio.Queue[TurnStreamEvent | None]
    result: TurnStreamEvent | None = None
    deferred: TurnStreamEvent | None = None
    event_id: str | None = None

    @asynccontextmanager
    async def transaction(
        self, scope: AbstractAsyncContextManager[AsyncSession],
    ) -> AsyncIterator[AsyncSession]:
        async with scope as session:
            yield session
        if self.result is not None:
            self._publish(self.result)

    def _publish(self, result: TurnStreamEvent) -> None:
        if self.deferred and result is self.result and result.event == "turn.completed":
            self.deferred.data["attempt"] = self.target.attempt
            self.queue.put_nowait(self.deferred)
        result.data.update(turn_id=self.target.turn_id, attempt=self.target.attempt)
        self.queue.put_nowait(result)

    async def recover(self, *, stopped: bool, text: str = "", changed: bool = False) -> None:
        """Recheck on another connection *after* the failed transaction has closed."""
        try:
            async with asyncio.timeout(5), db.independent_session_scope() as session:
                result = await self._resolve(session, stopped=stopped, text=text, changed=changed)
        except (Exception, asyncio.CancelledError) as exc:
            # A failed read, lock timeout or a lost repair commit is not proof of failure.
            logger.warning("轮次待核对 turn=%s attempt=%s type=%s",
                           self.target.turn_id, self.target.attempt, type(exc).__name__)
            result = TurnStreamEvent("turn.checking", {
                "retriable": False, "reason": "正在核对回复是否已保存，请勿重复发送",
            })
        self._publish(result)

    async def _resolve(self, session: AsyncSession, *, stopped: bool, text: str, changed: bool) -> TurnStreamEvent:
        target = self.target
        # Wait for a possible in-flight COMMIT before interpreting a nonterminal row.
        row = await session.scalar(select(Turn).where(
            Turn.id == target.turn_id, Turn.window_id == target.window_id,
        ).with_for_update())
        if row is None:
            raise LookupError("turn unavailable")
        if row.attempt != target.attempt:
            return TurnStreamEvent("turn.stopped", {"state": "stopped", "superseded": True})

        state = TurnState(row.state)
        if state in {TurnState.completed, TurnState.stopped, TurnState.failed}:
            # A matching state alone cannot authorize sending this process's candidate.
            if self.result and self.result.event == f"turn.{state.value}" and self.event_id:
                saved = await session.get(ActorEvent, self.event_id)
                if (saved and saved.causation_id == row.id and saved.window_id == row.window_id
                        and saved.type == self.result.event and saved.payload.get("attempt") == row.attempt):
                    return self.result
            if state is TurnState.completed:
                # Do not hand an unverified draft (or an artificial empty reply)
                # to a platform consumer. Reconnect using the saved attempt.
                raise LookupError("different completion")
            return TurnStreamEvent(f"turn.{state.value}", {"state": state.value, "replayed": True})

        if changed and state is not TurnState.stopping:
            # A duplicate caller must not terminate the task that owns this attempt.
            return TurnStreamEvent("turn.resumed", {"state": state.value, "replayed": True})
        conversation = ConversationService(session)
        stopping = stopped or state is TurnState.stopping
        # Voice jobs reserve the provider call in an earlier transaction.
        # Leave billing reconciliation to recover_synthesis_jobs, but do not
        # present a rolled back reply as completed or issue another request.
        await session.execute(update(Message).where(
            Message.window_id == row.window_id, Message.turn_id == row.id,
            Message.attempt == target.attempt, Message.role == "actor",
            Message.output_modality == "voice", Message.speech_state.in_(("synthesizing", "pending", "cancelled")),
        ).values(state="stopped" if stopping else "failed", speech_state="cancelled"))
        if stopping:
            await conversation.set_turn_state(row.id, TurnState.stopped)
            await conversation.correct_handled_for_turn(row.id, outcome="stopped", reason="轮次已停止")
            return TurnStreamEvent("turn.stopped", {"state": "stopped"})

        retriable = not await conversation.has_nonrepeatable_action(row.id)
        reason = "回复未保存，请重试" if retriable else "回复未保存，外部操作可能已执行，请先核对结果"
        await conversation.set_turn_state(
            row.id, TurnState.failed, error_code=ErrorCode.internal, error_detail=reason,
        )
        await conversation.correct_handled_for_turn(row.id, outcome="failed", reason=reason)
        return TurnStreamEvent("turn.failed", {
            "state": "failed", "text": text,
            "error": {"code": ErrorCode.internal.value, "message": reason, "retriable": retriable},
        })
