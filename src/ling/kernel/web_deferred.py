"""Identify the original Web input at resumption, without replaying a message or an attachment."""

from __future__ import annotations

from collections.abc import Awaitable, Callable
from dataclasses import dataclass

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from ling.domains.conversation.context_sources import visible_to_model
from ling.domains.deferred import service
from ling.domains.delivery_keys import digest, target_fingerprint
from ling.infra.models import DeferredReply, MemorySourceForgetMarker, Message, Window, utcnow


@dataclass(frozen=True)
class WebReplySource:
    message_id: str
    sequence: int
    revision: str
    invitation: bool


@dataclass
class ResumedReply:
    source: WebReplySource
    read: Callable[[AsyncSession, bool], Awaitable[tuple[WebReplySource | None, str]]]
    blocked: str = ""

    async def current(self, db: AsyncSession, *, lock: bool = False) -> bool:
        if not self.blocked:
            latest, reason = await self.read(db, lock)
            if latest != self.source:
                self.blocked = reason or "source_changed"
        return not self.blocked


def interrupted(reason: str) -> tuple[str, str, str]:
    return ("failed" if reason == "hard_deadline_exceeded" else "cancelled"), reason, ""


async def current_source(
    db: AsyncSession, lock: bool = False, *, reply_id: str, actor_id: str, window_id: str, subject_id: str,
    input_sequence: int, lease_owner: str, claim_generation: int, persona_id: str | None,
) -> tuple[WebReplySource | None, str]:
    row = await db.get(DeferredReply, reply_id, with_for_update={"read": True} if lock else None, populate_existing=True)
    if (
        not row or row.actor_id != actor_id or row.window_id != window_id or row.subject_id != subject_id
        or row.state != "claimed" or row.lease_owner != lease_owner or row.claim_generation != claim_generation
        or row.delivery_target is not None or row.input_sequence != input_sequence
    ):
        return None, "claim_expired"
    # Serialize with ConversationService.add_message before looking for newer input.
    window = await db.get(Window, window_id, with_for_update={"key_share": True} if lock else None, populate_existing=True)
    if not window or window.archived or window.actor_id != actor_id:
        return None, "window_gone"
    if window.channel not in service.SUPPORTED_CHANNELS or window.visibility == "group_scope":
        return None, "channel_unsupported"
    if window.subject_id != subject_id:
        return None, "subject_changed"
    if await service.input_preempted(db, window_id=window_id, input_sequence=input_sequence):
        return None, service.PREEMPT_REASON_NEW_INPUT

    # Older Web rows have no message ID. Never substitute the latest input for the original turn.
    query = select(Message).where(
        Message.window_id == window_id, Message.role == "user", Message.sequence == input_sequence,
        Message.id == row.source_message_id if row.source_message_id else Message.turn_id == row.source_turn_id,
        Message.state == "completed", Message.retracted_at.is_(None), Message.recalled_at.is_(None),
        Message.group_feedback_binding.is_(None), visible_to_model(),
        ~select(MemorySourceForgetMarker.message_id).where(MemorySourceForgetMarker.message_id == Message.id).exists(),
    ).execution_options(populate_existing=True)
    source = await db.scalar(query.with_for_update(read=True, of=Message) if lock else query)
    if (not source or source.turn_id not in {None, row.source_turn_id}
            or source.sender_subject_id not in {None, subject_id}):
        return None, "source_unavailable"
    invitation = False
    if source.reply_to_message_id and source.sender_subject_id == subject_id and source.turn_id == row.source_turn_id:
        from ling.kernel.work.invitation import sent_invitation

        original = await sent_invitation(db, window, subject_id, persona_id, source.reply_to_message_id)
        invitation = original is not None and original.sequence < source.sequence
    revision = digest([
        target_fingerprint(window), source.turn_id, source.attempt, source.sender_subject_id,
        source.text, source.reply_to_message_id, source.attachment_display, source.attachments_json, source.context_sources,
    ])
    # The final checks can have waited for a concurrent writer. Use the actual time here.
    now = utcnow()
    if now >= row.hard_deadline_at:
        return None, "hard_deadline_exceeded"
    if not row.lease_until or now >= row.lease_until:
        return None, "claim_expired"
    return WebReplySource(source.id, source.sequence, revision, invitation), ""
