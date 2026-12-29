"""Admit only the original speaker's own words, heard in this private conversation."""

from __future__ import annotations

from datetime import datetime, timedelta

from sqlalchemy import String, and_, cast, func, or_, select

from ling.domains.conversation.service import _platform_unread
from ling.infra.models import (
    ActorEvent,
    AttentionTicketRow,
    ConversationAttemptSnapshot,
    Message,
    MessageAttachment,
    Turn,
    Window,
)
from ling.kernel.scheduled_contact import _visible_inbound


async def pending_input_reason(db, window: str, subject: str, now: datetime) -> str | None:
    """A pending turn can interrupt a draft without exposing the unprocessed words.

    Use the window's actual unread counter, including missed messages only
    until that window is opened. Never count the proactive turn itself.
    """
    processing = select(Turn.id).where(
        Turn.id == Message.turn_id, Turn.window_id == window, Turn.state.in_(("pending", "streaming", "stopping")),
    ).correlate(Message).exists()
    # Opening a window can clear a badge while a burst or a busy-time
    # ticket is still queued. Only its visible inputs hold this conversation.
    queued = select(func.json_array_elements_text(AttentionTicketRow.message_ids)).where(
        AttentionTicketRow.window_id == window, AttentionTicketRow.subject_id == subject,
        AttentionTicketRow.state.in_(("pending", "claimed")),
    )
    unread = _platform_unread().is_(True)
    is_unread = await db.scalar(select(unread).select_from(Message).join(Window, Window.id == Message.window_id).where(
        *_visible_inbound(window, subject, now), or_(unread, processing, Message.id.in_(queued)),
    ).order_by(Message.sequence.desc()).limit(1))
    if is_unread is None:
        return None
    return "原私聊有未读来信，暂缓联系" if is_unread else "原私聊有待处理的来信，暂缓联系"


def _heard(window, person, persona, now):
    # Direct Web inputs have no platform attention flag. handled_as can be
    # assigned before inference, so require the actual completed attempt too.
    if window.channel != "web":
        # Platform replies can be staged for delivery. Attention proves the
        # incoming words were seen even when the outgoing reply later failed.
        attempt = select(Turn.id).join(
            ConversationAttemptSnapshot, ConversationAttemptSnapshot.turn_id == Turn.id,
        ).where(
            Turn.id == Message.turn_id, Turn.window_id == window.id,
            ConversationAttemptSnapshot.attempt == Turn.attempt, ConversationAttemptSnapshot.persona_id == persona,
        ).correlate(Message).exists()
        return and_(
            or_(Message.seen_at <= now, and_(Message.attention_state == "seen", Message.seen_at.is_(None))),
            or_(attempt, and_(Message.turn_id.is_(None), window.persona_id == persona)),
        )
    event = ActorEvent.payload
    completed = select(Turn.id).join(ActorEvent, ActorEvent.causation_id == Turn.id).where(
        Turn.id == Message.turn_id, Turn.window_id == window.id, Turn.state == "completed",
        ActorEvent.actor_id == window.actor_id, ActorEvent.persona_id == persona, ActorEvent.subject_id == person.id,
        ActorEvent.window_id == window.id, ActorEvent.type == "turn.completed", ActorEvent.origin == "model_inference",
        ActorEvent.occurred_at <= now, event["turn_id"].as_string() == Turn.id,
        event["window_id"].as_string() == window.id, event["attempt"].as_string() == cast(Turn.attempt, String),
        event["staged"].as_string() == "false", event["suppressed"].as_string() == "false",
        event["error"].as_string().is_(None), event["decision_hard"].as_string().is_distinct_from("true"),
    ).correlate(Message).exists()
    tracked = and_(
        Message.turn_id.is_(None), window.persona_id == persona,
        or_(Message.seen_at <= now, and_(Message.attention_state == "seen", Message.seen_at.is_(None))),
    )
    return or_(tracked, and_(
        completed, Message.handled_as.in_(("replied", "ignored", "deferred")),
        or_(Message.attention_state.is_(None), Message.attention_state == "seen", Message.seen_at <= now),
    ))


def readable(window, person, persona, now, policy):
    scope = (
        *_visible_inbound(window.id, person.id, now), Message.origin == "user_statement",
        Message.created_at >= now - timedelta(days=policy.max_retention_days),
    )
    return scope, select(Message).where(*scope, _heard(window, person, persona, now))


def plain_text(msg: Message) -> bool:
    return bool(msg.text.strip() and not (
        msg.context_sources or msg.attachments_json or msg.attachment_display or msg.audio_asset_id
    ))


async def words(db, query):
    msg = await db.scalar(query.with_for_update(read=True).execution_options(populate_existing=True))
    return msg if msg and plain_text(msg) else None


def unquoted(query):
    """A reply, attachment preview or external forward is not a standalone remark."""
    return query.where(
        Message.reply_to_message_id.is_(None),
        ~select(MessageAttachment.id).where(MessageAttachment.message_id == Message.id).correlate(Message).exists(),
    )
