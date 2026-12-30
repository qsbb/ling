"""Publish only the attempt whose transaction was confirmed."""

from __future__ import annotations

import asyncio
import logging
from collections.abc import AsyncIterator, Awaitable, Callable
from contextlib import AbstractAsyncContextManager, asynccontextmanager
from dataclasses import dataclass, field

from sqlalchemy import func, select, update
from sqlalchemy.ext.asyncio import AsyncSession

from ling.contracts.v1 import ErrorCode, Origin, TurnState
from ling.domains.attention.tickets import ClaimedTicket
from ling.domains.conversation.service import (
    ConversationService,
    ReplyReceiptTarget,
    TurnAttemptChanged,
)
from ling.domains.proactive.unsent_drafts import DraftSelection
from ling.infra import db
from ling.infra.models import ActorEvent, Message, Subject, Turn, Window, utcnow
from ling.infra.security import new_id
from ling.kernel.call_delivery import LiveReply

logger = logging.getLogger(__name__)


@dataclass(frozen=True)
class StagedReply:
    """Worker-local output, not a conversation message or a resumable SSE event."""

    text: str = field(repr=False)
    attempt: int
    model_label: str | None
    origin: Origin
    context_sources: tuple[str, ...]
    chose_voice: bool
    incomplete: str | None = None
    # Every delivery part can name its eventual local message before it
    # exists. Only a successful receipt promotes the confirmed part.
    message_id: str = field(default_factory=lambda: new_id("msg"), init=False)


type _Recheck = Callable[[AsyncSession, TurnStreamEvent], Awaitable[TurnStreamEvent | None]]


@dataclass
class TurnStreamEvent:
    """SSE 事件的服务端表示。"""

    event: str
    data: dict[str, object] = field(default_factory=dict, repr=False)
    # Process-local capability. Never place this or the draft in checking.data.
    _recheck: _Recheck | None = field(default=None, init=False, repr=False, compare=False)


@dataclass(frozen=True)
class _InputScope:
    actor_id: str
    subject_id: str
    generation: int | None
    audience: tuple[object, ...]
    sources: frozenset[str]


def _audience(window: Window) -> tuple[object, ...]:
    return (
        window.channel, window.visibility, window.subject_id, window.origin_status,
        window.origin_instance_id, window.connector_window_ref, window.platform_identity,
        window.platform_account_ref, window.archived,
    )


class TurnSourceChanged(RuntimeError):
    """A proposal no longer belongs to the audience or inputs that produced it."""


async def recheck_private_result(item: TurnStreamEvent) -> TurnStreamEvent | None:
    """Consume a local candidate once. Delivery still requires fresh authorization and receipts."""
    if not isinstance(item, TurnStreamEvent) or item.event != "turn.checking" or item._recheck is None:
        return None
    # Take before awaiting so two consumers cannot both obtain a draft.
    check, item._recheck = item._recheck, None
    try:
        async with asyncio.timeout(5), db.independent_session_scope() as session:
            return await check(session, item)
    except Exception:
        return None


def _local_check(
    scope: _InputScope, target: ReplyReceiptTarget, event_id: str, candidate: TurnStreamEvent,
) -> _Recheck:
    # A local closure cannot be pickled into a job. Copies of the item share
    # the same claim and cannot release the candidate twice.
    claimed = False

    async def check(session: AsyncSession, item: TurnStreamEvent) -> TurnStreamEvent | None:
        nonlocal claimed
        if claimed:
            return None
        claimed = True
        return await _verify_private(scope, target, event_id, candidate, session, item)

    return check


async def _verify_private(
    scope: _InputScope, target: ReplyReceiptTarget, event_id: str, candidate: TurnStreamEvent,
    session: AsyncSession, item: TurnStreamEvent,
) -> TurnStreamEvent | None:
    if (item.data.get("turn_id") != target.turn_id or type(item.data.get("attempt")) is not int
            or item.data.get("attempt") != target.attempt
            or candidate.event != "turn.completed" or candidate.data.get("state") != "completed"
            or candidate.data.get("turn_id") != target.turn_id or candidate.data.get("suppressed_reason")):
        return None
    current = await session.scalar(select(Turn).where(
        Turn.id == target.turn_id, Turn.window_id == target.window_id,
        Turn.attempt == target.attempt, Turn.state == TurnState.completed.value,
    ).with_for_update())
    if current is None:
        return None
    event = await session.get(ActorEvent, event_id)
    if (event is None or event.actor_id != scope.actor_id or event.subject_id != scope.subject_id
            or event.window_id != target.window_id or event.causation_id != target.turn_id
            or event.type != candidate.event or (event.valid_until and event.valid_until <= utcnow())):
        return None
    facts = event.payload
    draft = candidate.data.get("staged_reply")
    message = candidate.data.get("message")
    if (facts.get("window_id") != target.window_id or facts.get("turn_id") != target.turn_id
            or type(facts.get("attempt")) is not int or facts["attempt"] != target.attempt
            or facts.get("suppressed") is not False or facts.get("staged") is not (draft is not None)
            or "message_id" not in facts or (draft is None) == (message is None)):
        return None

    window = await session.get(Window, target.window_id)
    if (window is None or window.actor_id != scope.actor_id or window.archived
            or not window.channel or window.channel == "web" or _audience(window) != scope.audience):
        return None
    generation = await session.scalar(select(Subject.forget_generation).where(Subject.id == scope.subject_id))
    if generation != scope.generation:
        return None
    if scope.sources:
        available = await session.scalars(select(Message.id).where(
            Message.window_id == target.window_id, Message.role == "user", Message.id.in_(scope.sources),
            Message.retracted_at.is_(None), Message.recalled_at.is_(None), Message.memory_hidden_at.is_(None),
        ))
        if frozenset(available) != scope.sources:
            return None

    replies = (await session.scalars(select(Message).where(
        Message.turn_id == target.turn_id, Message.window_id == target.window_id,
        Message.role == "actor", Message.attempt == target.attempt,
    ).limit(2))).all()
    if draft is not None:
        # A promoted draft now belongs to the receipt path. Never send it again.
        if (not isinstance(draft, StagedReply) or draft.attempt != target.attempt
                or replies or facts["message_id"] is not None):
            return None
    else:
        if len(replies) != 1 or not isinstance(message, dict):
            return None
        reply = replies[0]
        if (reply.id != facts["message_id"] or message.get("message_id") != reply.id
                or reply.state != "completed" or reply.retracted_at or reply.recalled_at
                or reply.memory_hidden_at or reply.delivery_confirmed_at or reply.recall_attempted_at
                or reply.speech_delivery_state == "delivered" or reply.output_modality != message.get("output_modality")
                or (reply.output_modality != "voice" and message.get("text") != reply.text)
                or (reply.output_modality == "voice" and (
                    reply.speech_state != "ready" or not reply.audio_asset_id
                    or message.get("audio_asset_id") != reply.audio_asset_id
                ))):
            return None
    candidate.data["attempt"] = target.attempt
    return candidate


@dataclass
class TurnSettlement:
    """Deltas bypass this buffer. Deferred work and final replies require a commit."""

    target: ReplyReceiptTarget
    queue: asyncio.Queue[TurnStreamEvent | None]
    result: TurnStreamEvent | None = None
    deferred: TurnStreamEvent | None = None
    event_id: str | None = None
    live_reply: LiveReply | None = field(default=None, init=False, repr=False)
    ticket_claim: ClaimedTicket | None = field(default=None, init=False, repr=False)
    device_options: tuple = field(default=(), init=False, repr=False)
    source_ids: tuple[str, ...] = field(default=(), init=False, repr=False)
    draft: DraftSelection | None = field(default=None, init=False, repr=False)
    after_commit: Callable[[], Awaitable[None]] | None = field(default=None, init=False, repr=False)
    _private: _InputScope | None = field(default=None, init=False, repr=False)
    _inputs: _InputScope | None = field(default=None, init=False, repr=False)

    def remember_input(self, window: Window, subject_id: str, generation: int | None) -> None:
        self._inputs = _InputScope(
            window.actor_id, subject_id, generation, _audience(window), frozenset(self.source_ids),
        )

    @property
    def source_generation(self) -> int | None:
        return self._inputs.generation if self._inputs is not None else None

    async def check_attempt(self, session: AsyncSession, *, lock: bool = False) -> None:
        """One snapshot per outgoing batch. Only lock for dispatch or final settlement."""
        if self.ticket_claim and not await self.ticket_claim.current(session):
            raise TurnAttemptChanged(self.target.turn_id)
        scope, target = self._inputs, self.target
        if scope is None:
            return
        generation = select(Subject.forget_generation).where(Subject.id == scope.subject_id)
        inputs = select(Message.id).where(
            Message.window_id == target.window_id, Message.id.in_(scope.sources), Message.role == "user",
            Message.sender_subject_id == scope.subject_id, Message.retracted_at.is_(None),
            Message.recalled_at.is_(None), Message.memory_hidden_at.is_(None),
        )
        if lock:
            generation = generation.with_for_update()
            inputs = inputs.with_for_update()
        # Count the selected (and, on commit, locked) originals, never unrelated history.
        count = select(func.count()).select_from(inputs.subquery()).scalar_subquery()
        query = select(Turn.state, Window, generation.scalar_subquery(), count).join_from(
            Turn, Window, Window.id == Turn.window_id,
        ).where(
            Turn.id == target.turn_id, Turn.window_id == target.window_id, Turn.attempt == target.attempt,
        ).execution_options(populate_existing=True)
        if lock:
            # FOR NO KEY UPDATE still excludes changes to the audience and
            # attempt. FOR UPDATE would also wait for foreign keys of a new
            # incoming turn, which may itself be waiting to append to this window.
            query = query.with_for_update(key_share=True)
        row = (await session.execute(query)).one_or_none()
        if row is None or row[0] != TurnState.streaming.value:
            raise TurnAttemptChanged(target.turn_id)
        _, window, current_generation, visible = row
        if (window.actor_id != scope.actor_id or _audience(window) != scope.audience
                or current_generation != scope.generation or visible != len(scope.sources)):
            raise TurnSourceChanged

    async def remember_private_scope(
        self, session: AsyncSession, window: Window, *, actor_id: str,
        subject_id: str, generation: int | None, poll_target: str | None,
    ) -> None:
        if not window.channel or window.channel == "web" or generation is None:
            return
        sources = await session.scalars(select(Message.id).where(
            Message.turn_id == self.target.turn_id, Message.window_id == window.id, Message.role == "user",
        ))
        ids = frozenset(sources)
        if poll_target:
            ids = ids.union((poll_target,))
        self._private = _InputScope(actor_id, subject_id, generation, _audience(window), ids)

    @asynccontextmanager
    async def transaction(
        self, scope: AbstractAsyncContextManager[AsyncSession],
    ) -> AsyncIterator[AsyncSession]:
        async with scope as session:
            yield session
        if self.result is not None:
            await self._finish(self.result)

    async def _finish(self, result: TurnStreamEvent) -> None:
        if result is self.result and self.after_commit and result.event == "turn.completed":
            await self.after_commit()
        self._publish(result)

    def _publish(self, result: TurnStreamEvent) -> None:
        if self.deferred and result is self.result and result.event == "turn.completed":
            self.deferred.data["attempt"] = self.target.attempt
            self.queue.put_nowait(self.deferred)
        result.data.update(turn_id=self.target.turn_id, attempt=self.target.attempt)
        self.queue.put_nowait(result)

    async def recover(self, *, stopped: bool, text: str = "", changed: bool = False) -> None:
        """Recheck on another connection *after* the failed transaction has closed."""
        if self.live_reply is not None:
            text = ""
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
            if (self._private and self.event_id and self.result
                    and self.result.event == "turn.completed"
                    and (self.result.data.get("staged_reply") or self.result.data.get("message"))):
                result._recheck = _local_check(self._private, self.target, self.event_id, self.result)
        await self._finish(result)

    async def _resolve(self, session: AsyncSession, *, stopped: bool, text: str, changed: bool) -> TurnStreamEvent:
        target = self.target
        # Wait for a possible in-flight COMMIT before interpreting a nonterminal row.
        row = await session.scalar(select(Turn).where(
            Turn.id == target.turn_id, Turn.window_id == target.window_id,
        ).with_for_update())
        if row is None:
            raise LookupError("turn unavailable")
        conversation = ConversationService(session)
        if row.attempt != target.attempt:
            prior = await conversation.saved_attempt_state(row, attempt=target.attempt)
            if prior == TurnState.completed:
                raise LookupError("superseded completion")
            # A late cancellation ends this stream, but cannot change a
            # failure already established by another process.
            prior = prior or TurnState.stopped.value
            return TurnStreamEvent(f"turn.{prior}", {
                "state": prior, "superseded": True, "retriable": False,
            })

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
