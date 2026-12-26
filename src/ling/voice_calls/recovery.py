"""Finalize an abandoned private call without reopening a microphone or rerunning a turn."""

from __future__ import annotations

import asyncio
import contextlib
import logging
from collections.abc import AsyncIterator

from cryptography.exceptions import InvalidTag
from sqlalchemy import select, update
from sqlalchemy.ext.asyncio import AsyncSession

from ling.contracts.v1 import Origin, TurnState
from ling.domains.conversation.service import ConversationService
from ling.infra.db import session_scope
from ling.infra.models import Message, Subject, Turn, UniversalCall, User, Window, utcnow
from ling.infra.security import SecretBox
from ling.infra.voice_calls import CallInput, CallOutput, VoiceCall
from ling.kernel.call_delivery import SpokenContext
from ling.kernel.pending_reply import pending_sources_current
from ling.kernel.turn_settlement import TurnSourceChanged
from ling.universal import service as u
from ling.voice_calls.evidence import Prefix

log = logging.getLogger(__name__)


def _read_prefix(box: SecretBox, output: CallOutput) -> Prefix | None:
    if not output.sealed_prefix or not 0 < output.confirmed_until <= output.played_until:
        return None
    try:
        saved = Prefix.model_validate_json(box.decrypt(output.sealed_prefix))
    except (InvalidTag, ValueError, OverflowError):
        return None
    if (
        saved.call_id != output.call_id
        or saved.output_id != output.output_id
        or saved.input_id != output.input_id
        or saved.kind != output.kind
        or saved.turn_id != output.turn_id
        or saved.attempt != output.attempt
        or saved.confirmed != output.confirmed_until
    ):
        return None
    return saved


async def check_sources(
    db: AsyncSession,
    call: VoiceCall,
    *,
    subject_id: str,
    window_scope: str,
    context: SpokenContext,
    turn_id: str | None,
) -> None:
    """Check the same private audience, deletion generation and exact original messages."""
    wid = call.window_id
    if not wid or not window_scope or context.generation is None:
        raise TurnSourceChanged
    window = await db.get(Window, wid, with_for_update={"key_share": True}, populate_existing=True)
    if not window or window.channel != "web" or window.subject_id != subject_id:
        raise TurnSourceChanged
    owner = await db.scalar(
        select(User.subject_id)
        .where(User.id == call.owner, User.role == "owner", ~User.disabled)
        .with_for_update(read=True)
    )
    generation = await db.scalar(
        select(Subject.forget_generation).where(Subject.id == subject_id).with_for_update(read=True)
    )
    if owner != subject_id or generation != context.generation:
        raise TurnSourceChanged
    try:
        if await u.scope(db, call.actor_id, wid, "input") != window_scope:
            raise TurnSourceChanged
    except u.Rejected:
        raise TurnSourceChanged from None
    originals = select(Message.id).where(
        Message.window_id == wid,
        Message.recalled_at.is_(None),
        Message.retracted_at.is_(None),
        Message.memory_hidden_at.is_(None),
    )
    if turn_id:
        # A regular reply can only be attached to all the inputs of its own turn.
        if not context.source_ids:
            raise TurnSourceChanged
        originals = originals.where(
            Message.turn_id == turn_id,
            Message.role == "user",
            Message.sender_subject_id == subject_id,
        )
    else:
        # An independent greeting can be produced without any preceding history.
        originals = originals.where(Message.id.in_(context.source_ids))
    if set(await db.scalars(originals.with_for_update(read=True))) != set(context.source_ids):
        raise TurnSourceChanged


async def _save(
    db: AsyncSession,
    conversation: ConversationService,
    call: VoiceCall,
    output: CallOutput,
    prefix: Prefix,
) -> str:
    assert call.window_id
    context = prefix.context
    await check_sources(
        db,
        call,
        subject_id=prefix.subject_id,
        window_scope=prefix.window_scope,
        context=context,
        turn_id=output.turn_id,
    )
    message = await conversation.add_message(
        call.window_id,
        role="actor",
        text=prefix.text,
        turn_id=output.turn_id,
        attempt=output.attempt or 1,
        origin=Origin.tool_receipt if context.literal else Origin.model_inference,
        model_label=context.model_label,
        context_sources=context.context_sources,
    )
    if context.context_sources and not await pending_sources_current(
        db, call.window_id, message.message_id, prefix.subject_id, context.context_sources, None
    ):
        raise TurnSourceChanged
    if context.hidden:
        await db.execute(
            update(Message)
            .where(Message.id == message.message_id)
            .values(memory_hidden_at=utcnow())
        )
    return message.message_id


async def _attempt(db: AsyncSession, call: VoiceCall, output: CallOutput) -> Turn | None:
    if not output.input_id or not output.turn_id or not output.attempt:
        return None
    source = await db.get(CallInput, (call.id, output.input_id))
    if not source or (source.turn_id, source.attempt) != (output.turn_id, output.attempt):
        return None
    turn = await db.get(Turn, output.turn_id, with_for_update=True, populate_existing=True)
    if (
        not turn
        or turn.window_id != call.window_id
        or turn.client_turn_id != f"call:{call.id}:{output.input_id}"
        or turn.attempt != output.attempt
        or turn.state not in {"streaming", "pending", "stopping"}
        or await db.scalar(
            select(Message.id)
            .where(
                Message.turn_id == turn.id,
                Message.role == "actor",
                Message.attempt == turn.attempt,
            )
            .limit(1)
        )
    ):
        return None
    return turn


async def _close_open(
    db: AsyncSession, box: SecretBox, call: VoiceCall, output: CallOutput
) -> None:
    """Caller holds the call and output locks. The encrypted scratch copy is single-use."""
    prefix = _read_prefix(box, output)
    output.sealed_prefix = ""
    output.state = "unknown"
    if not call.window_id or call.purpose != "call" or output.message_id:
        return
    turn = None
    if output.kind == "reply":
        turn = await _attempt(db, call, output)
        if not turn:
            return
    elif output.kind not in {"listener", "initiative"} or output.turn_id or output.input_id:
        return
    conversation = ConversationService(db, actor_id=call.actor_id, persona_id=call.persona_id)
    if prefix and call.connected_at:
        try:
            # A source may have become private while the process was down.
            # Discard the candidate and its window counters as a single unit.
            async with db.begin_nested():
                output.message_id = await _save(db, conversation, call, output, prefix)
        except TurnSourceChanged:
            pass
    if turn:
        if output.message_id:
            await conversation.set_turn_state(turn.id, TurnState.completed)
            await conversation.correct_handled_for_turn(turn.id, outcome="replied")
        else:
            await conversation.set_turn_state(turn.id, TurnState.stopped)
            await conversation.correct_handled_for_turn(
                turn.id, outcome="stopped", reason="通话中断，未能确认可保留的回复"
            )


async def expire_call(db: AsyncSession, row: VoiceCall, reason: str, box: SecretBox) -> None:
    """Release an invitation or settle abandoned outputs in the same transaction as closure."""
    if row.ended_at:
        return
    row.ended_at = utcnow()
    row.ticket_digest = ""
    row.reason = reason
    row.status = "ended"
    outputs = await db.scalars(
        select(CallOutput)
        .where(CallOutput.call_id == row.id, CallOutput.state == "open")
        .order_by(CallOutput.output_id)
        .with_for_update()
    )
    for output in outputs:
        await _close_open(db, box, row, output)
    if row.endpoint:
        # Only the bound media connection can report these gestures. Once
        # closed, a requested stop is not evidence that the device stopped.
        await db.execute(
            update(UniversalCall)
            .where(
                UniversalCall.endpoint == row.endpoint,
                UniversalCall.generation == row.generation,
                UniversalCall.source == row.window_id,
                UniversalCall.state.in_(u.SENT),
                UniversalCall.context["voice_call"].as_string() == row.id,
            )
            .values(state="unknown", sealed="")
        )
    await db.flush()


async def recover_expired(box: SecretBox, actor_id: str) -> int:
    """Claim one abandoned session per transaction. A different replica may still be live."""
    count = 0
    while True:
        async with session_scope() as db:
            item = await db.scalar(
                select(VoiceCall)
                .where(
                    VoiceCall.actor_id == actor_id,
                    VoiceCall.ended_at.is_(None),
                    VoiceCall.expires_at <= utcnow(),
                )
                .order_by(VoiceCall.expires_at)
                .limit(1)
                .with_for_update(skip_locked=True)
            )
            if item is None:
                return count
            await expire_call(db, item, "expired", box)
            count += 1


@contextlib.asynccontextmanager
async def recover_calls(box: SecretBox, actor_id: str) -> AsyncIterator[None]:
    from ling.voice_calls.tickets import LIVE_TTL

    async def run() -> None:
        while True:
            try:
                await recover_expired(box, actor_id)
            except Exception as exc:
                log.warning("通话结算待重试 type=%s", type(exc).__name__)
            await asyncio.sleep(LIVE_TTL.total_seconds())

    task = asyncio.create_task(run(), name="call-recovery")
    try:
        yield
    finally:
        task.cancel()
        await asyncio.gather(task, return_exceptions=True)
