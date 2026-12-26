"""Read an invitation exchange in its original chat. No reader profile or stored quotes."""

from __future__ import annotations

from datetime import datetime, timedelta, tzinfo
from typing import TYPE_CHECKING

from sqlalchemy import String, and_, cast, or_, select

from ling.infra.models import (
    ActorEvent,
    Message,
    ProactiveDraftBinding,
    ProactiveOpportunity,
    Subject,
    Turn,
    Window,
    WorkRow,
)
from ling.kernel.scheduled_contact import _message_topic, _visible_inbound
from ling.kernel.work.invitation import authorized, receipt
from ling.settings.service import published_memory_policy

if TYPE_CHECKING:
    from sqlalchemy.ext.asyncio import AsyncSession

    from ling.config import Settings


def _heard(window, person, persona, now):
    # Direct Web inputs have no platform attention flag. handled_as can be
    # assigned before inference, so require the actual completed attempt too.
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


async def _words(db, query):
    msg = await db.scalar(query.with_for_update(read=True).execution_options(populate_existing=True))
    if (not msg or not msg.text.strip() or msg.context_sources or msg.attachments_json
            or msg.attachment_display or msg.audio_asset_id):
        return None
    return msg


def _opening_quote(text: str, body: str) -> str | None:
    # The reader can edit the entire message. Only set aside a standalone
    # quotation at the start if it still matches this exact manuscript.
    if text.startswith("「"):
        end = len(text) - 1 if text.endswith("」") else text.rfind("」\n")
        while end > 1 and text[1:end] not in body:
            end = text.rfind("」\n", 1, end)
        if end > 1 and text[1:end].strip():
            return text[1:end]
    return None


def _reader_reply(at: str, text: str, body: str) -> dict[str, str | bool]:
    if quote := _opening_quote(text, body):
        comment = text[len(quote) + 3:]
        if comment.strip():
            return {"当时": at, "引用作品后写道": comment}
        return {"当时": at, "仅引用了原文": True}
    return {"当时": at, "原话": text}


def quote_position(text: str, body: str) -> tuple[int, int] | None:
    """The reader may have selected any occurrence, even overlapping ones."""
    if quote := _opening_quote(text, body):
        start = body.index(quote)
        if body.find(quote, start + 1) == -1:
            return start, start + len(quote)
    return None


async def last_quote(db: AsyncSession, parent: Message, subject_id: str, body: str, now: datetime):
    """A place to return to when the reader opens the work. No claim that anyone read it."""
    reply = await _words(db, select(Message).where(
        *_visible_inbound(parent.window_id, subject_id, now), Message.origin == "user_statement",
        Message.reply_to_message_id == parent.id, Message.sequence > parent.sequence,
        Message.created_at >= parent.created_at, Message.text.startswith("「"),
    ).order_by(Message.sequence.desc()).limit(1))
    return quote_position(reply.text, body) if reply else None


async def conversation(
    db: AsyncSession, settings: Settings, window: Window, person: Subject, persona: str,
    now: datetime, zone: tzinfo, latest: int,
) -> tuple[dict[str, object], list[str]]:
    """At most the current remark and a direct reply to a still readable invitation."""
    if not latest or person.trust_level == "stranger":
        return {}, []
    policy = await published_memory_policy(db)
    if policy.max_injected_memories <= 0 or policy.records_on_request:
        return {}, []
    scope = (
        *_visible_inbound(window.id, person.id, now), Message.origin == "user_statement",
        Message.created_at >= now - timedelta(days=policy.max_retention_days),
    )
    heard = select(Message).where(*scope, _heard(window, person, persona, now))
    current = await _words(db, heard.where(Message.sequence == latest, Message.reply_to_message_id.is_(None)))
    context: dict[str, object] = {}
    refs: list[str] = []
    if current:
        context["recent"] = current.text
        moment = current.created_at.astimezone(zone).isoformat()
        context["recent_at"] = moment
        refs.extend((_message_topic(current), moment))
    if current and policy.max_injected_memories == 1:
        return context, refs

    # Locate a reference without loading a reader's text. Ordinary quotes,
    # matching invitation wording and opening the manuscript do not qualify.
    candidate = select(
        Message.id, Message.reply_to_message_id, Message.sequence, ProactiveOpportunity,
    ).select_from(Message).join(
        ProactiveDraftBinding, ProactiveDraftBinding.snapshot["message_id"].as_string() == Message.reply_to_message_id,
    ).join(
        ProactiveOpportunity, ProactiveOpportunity.id == ProactiveDraftBinding.opportunity_id,
    ).join(WorkRow, WorkRow.source["invitation"]["opportunity"].astext == ProactiveOpportunity.id).where(
        *scope, Message.reply_to_message_id.is_not(None), ProactiveOpportunity.actor_id == window.actor_id,
        ProactiveOpportunity.subject_id == person.id, ProactiveOpportunity.target_window_id == window.id,
        ProactiveOpportunity.state == "sent", ProactiveOpportunity.sent_at <= Message.created_at,
    ).order_by(Message.sequence.desc()).limit(1).execution_options(populate_existing=True)
    prior = (await db.execute(candidate)).first()
    if not prior:
        return context, refs
    mid, quote, sequence, row = prior
    edition = await authorized(db, settings, row, now, lock=True)
    if not edition:
        return context, refs
    parent = await receipt(db, row)
    if not parent or parent.id != quote or parent.sequence >= sequence:
        return context, refs
    reply = await _words(db, heard.where(
        Message.id == mid, Message.reply_to_message_id == parent.id, Message.sequence == sequence,
        Message.created_at >= row.sent_at,
    ))
    if reply:
        moment = reply.created_at.astimezone(zone).isoformat()
        context["previous_invitation_reply"] = _reader_reply(moment, reply.text, edition.draft.data["body"])
        refs.extend((row.id, parent.id, moment, _message_topic(reply)))
    return context, refs
