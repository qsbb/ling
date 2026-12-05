"""Read only proven attachments in the current quote. Keep bytes out of durable chat records."""

import asyncio
import logging
from collections.abc import Awaitable, Callable
from dataclasses import replace
from datetime import timedelta
from typing import TYPE_CHECKING

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from ling.contracts.v1 import InteractionEnvelope
from ling.domains.consent.service import ConsentService
from ling.domains.conversation.service import QuoteAttachment, ReplyReference
from ling.domains.media.service import INBOUND_SCOPE
from ling.domains.media.text_reader import (
    DEADLINE_SECONDS,
    MAX_BYTES,
    MAX_CHARS,
    MAX_FILES,
    RETRY_SECONDS,
    AttachmentReadError,
    preflight,
    read_text,
)
from ling.infra.models import Message, MessageAttachment, Window, utcnow
from ling.kernel.visibility import group_id_from_window_ref
from ling.kernel.voice_quotes import choose_to_read_file

if TYPE_CHECKING:
    from ling.models.router import ModelRouter
    from ling.ports.config import EffectiveConfig

logger = logging.getLogger("ling.kernel.quotes")
STATES = frozenset(
    {
        "unsupported_type",
        "too_large",
        "not_text",
        "expired",
        "consent_required",
        "channel_unavailable",
        "failed",
        "timeout",
        "unavailable",
        "not_requested",
        "readable",
    }
)

Refresh = Callable[[MessageAttachment], Awaitable[dict | None]]


async def _visible(session: AsyncSession, msg: str, window: Window) -> Message | None:
    return await session.scalar(
        select(Message)
        .where(
            Message.id == msg,
            Message.window_id == window.id,
            Message.recovery_record_only.is_(False),
            Message.retracted_at.is_(None),
            Message.recalled_at.is_(None),
            Message.memory_hidden_at.is_(None),
        )
        .execution_options(populate_existing=True)
    )


async def _authorized(session: AsyncSession, sender: str | None, owner: str | None) -> bool:
    svc = ConsentService(session)
    for subject in {sender, owner} - {None}:
        if subject and await svc.is_active(subject, INBOUND_SCOPE):
            return True
    return False


async def read_quote_files(
    session: AsyncSession,
    reference: ReplyReference,
    *,
    window: Window,
    envelope: InteractionEnvelope,
    connector: object,
    router: "ModelRouter | None",
    config: "EffectiveConfig",
    question: str,
    refresh: Refresh | None = None,
) -> ReplyReference:
    if (
        not reference.message
        or not reference.attachments
        or window.channel != "onebot"
        or window.archived
    ):
        return reference
    mid = reference.message.message_id
    group = group_id_from_window_ref(envelope.window_ref)
    deadline: float | None = None
    wants_content: bool | None = None
    remaining_chars = MAX_CHARS
    count = 0
    items: list[QuoteAttachment] = []
    for item in reference.attachments:
        if item.kind not in {"file", "onlinefile", "unknown"}:
            items.append(item)
            continue
        if item.kind != "file":
            items.append(replace(item, read_state="unsupported_type"))
            continue
        if count >= MAX_FILES or remaining_chars <= 0:
            items.append(item)
            continue
        count += 1
        row = await session.scalar(
            select(MessageAttachment)
            .where(
                MessageAttachment.id == item.id,
                MessageAttachment.actor_id == window.actor_id,
                MessageAttachment.window_id == window.id,
                MessageAttachment.message_id == mid,
            )
            .with_for_update(skip_locked=True)
        )
        message = await _visible(session, mid, window)
        if not message:
            return replace(reference, message=None, attachments=())
        if row is None:
            items.append(replace(item, read_state="unavailable"))
            continue
        # Keep the source scope independent of the questioner's identity.
        ref = row.platform_ref
        receiver = envelope.receiver_account_ref
        if (
            not receiver
            or ref.get("instance") != envelope.connector_instance
            or ref.get("receiver") != receiver
            or getattr(connector, "instance_id", None) != envelope.connector_instance
        ):
            items.append(replace(item, read_state="channel_unavailable"))
            continue
        moment = utcnow()
        excerpt = ""
        total = None
        if not await _authorized(session, message.sender_subject_id, window.subject_id):
            items.append(replace(item, read_state="consent_required"))
            continue
        if row.read_state in {"expired", "unsupported_type", "not_text", "too_large"} or (
            row.read_state in {"channel_unavailable", "failed", "timeout"}
            and row.read_at
            and moment - row.read_at < timedelta(seconds=RETRY_SECONDS)
        ):
            items.append(replace(item, read_state=row.read_state))
            continue
        try:
            preflight(row.display_name, row.size_bytes)
            getter = getattr(connector, "fetch_quoted_file", None)
            check = getattr(connector, "recovery_header_matches", None)
            if not callable(getter) or not callable(check) or not check(receiver):
                raise AttachmentReadError("channel_unavailable")
            if wants_content is None:
                wants_content = await choose_to_read_file(router, config, question)
                if wants_content:
                    deadline = asyncio.get_running_loop().time() + DEADLINE_SECONDS
            if not wants_content:
                items.append(replace(item, read_state="not_requested"))
                continue
            # Do not rely on pre-model checks for external I/O after a slow choice.
            if not await _visible(session, mid, window):
                return replace(reference, message=None, attachments=())
            if not check(receiver):
                raise AttachmentReadError("channel_unavailable")
            if not await _authorized(session, message.sender_subject_id, window.subject_id):
                raise AttachmentReadError("consent_required")
            async with asyncio.timeout_at(deadline):
                try:
                    raw = await getter(
                        file_id=ref.get("file_id"),
                        url=ref.get("url"),
                        group_id=group,
                        max_bytes=MAX_BYTES,
                    )
                except AttachmentReadError as exc:
                    if exc.state != "expired" or refresh is None:
                        raise
                    fresh = await refresh(row)
                    if not fresh:
                        raise
                    raw = await getter(
                        file_id=fresh.get("file_id"),
                        url=fresh.get("url"),
                        group_id=group,
                        max_bytes=MAX_BYTES,
                    )
            parsed = read_text(raw)
            if not await _visible(session, mid, window):
                return replace(reference, message=None, attachments=())
            if not await _authorized(session, message.sender_subject_id, window.subject_id):
                raise AttachmentReadError("consent_required")
            excerpt, total = parsed.excerpt[:remaining_chars], parsed.chars
            remaining_chars -= len(excerpt)
            row.content_sha256 = parsed.sha256
            row.text_chars_total = total
            state = "readable"
        except AttachmentReadError as exc:
            state = exc.state if exc.state in STATES else "failed"
        except TimeoutError:
            state = "timeout"
        except (ConnectionError, OSError):
            state = "failed"
        # Deliberately retain *zero* bytes after this turn, not a durable plaintext cache.
        row.read_state, row.read_reason, row.read_at = state, state, moment
        row.expires_at, row.text_excerpt = moment, None
        items.append(replace(item, read_state=state, excerpt=excerpt, total_chars=total))
        logger.info("quote_attachment_read kind=file state=%s", state)
    return replace(reference, attachments=tuple(items))


async def recheck_quote_content(session: AsyncSession, reference: ReplyReference, *, window_id: str, actor_id: str) -> ReplyReference:
    """Fresh read before model context assembly; an intervening recall/revocation wins."""
    if not reference.message or not any(a.excerpt for a in reference.attachments):
        return reference
    window = await session.get(Window, window_id, populate_existing=True)
    if window is None or window.archived or window.actor_id != actor_id:
        return replace(reference, message=None, attachments=())
    source = await _visible(session, reference.message.message_id, window)
    if source is None:
        return replace(reference, message=None, attachments=())
    if not await _authorized(session, source.sender_subject_id, window.subject_id):
        return replace(reference, attachments=tuple(
            replace(a, read_state="consent_required", excerpt="", total_chars=None) if a.excerpt else a
            for a in reference.attachments
        ))
    return reference
