"""Read only proven attachments in the current quote. Keep bytes out of durable chat records."""

import asyncio
import logging
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, replace
from datetime import timedelta
from typing import TYPE_CHECKING

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from ling.contracts.v1 import InteractionEnvelope
from ling.domains.consent.service import ConsentService
from ling.domains.conversation.service import MAX_QUOTE_ATTACHMENTS_SHOWN, ReplyReference
from ling.domains.media.service import INBOUND_SCOPE
from ling.domains.media.text_reader import (
    DEADLINE_SECONDS,
    MAX_BYTES,
    MAX_CHARS,
    RETRY_SECONDS,
    AttachmentReadError,
    preflight,
    read_text,
)
from ling.infra.models import Message, MessageAttachment, Window, utcnow
from ling.kernel.visibility import group_id_from_window_ref
from ling.kernel.voice_quotes import QuotedFileCandidate, choose_quoted_files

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



def _prior_failure(row: MessageAttachment) -> str | None:
    if row.read_state in {"expired", "unsupported_type", "not_text", "too_large"} or (
        (row.read_state in {"failed", "timeout"} or
         (row.read_state == "channel_unavailable" and row.read_reason == "channel_unavailable_direct"))
        and row.read_at and utcnow() - row.read_at < timedelta(seconds=RETRY_SECONDS)
    ):
        return row.read_state
    return None


@dataclass(frozen=True)
class ContentOrigin:
    connector_instance: str
    receiver_account_ref: str | None
    window_ref: str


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
    return await _resolve_files(
        session, reference, window=window,
        origin=ContentOrigin(envelope.connector_instance, envelope.receiver_account_ref, envelope.window_ref),
        connector=connector, router=router, config=config, question=question, refresh=refresh,
    )


async def open_selected_file(
    session: AsyncSession, reference: ReplyReference, *, window: Window, origin: ContentOrigin,
    connector: object, selected_id: str,
) -> ReplyReference:
    """An explicit current-turn Open action already selected exactly one visible attachment."""
    return await _resolve_files(
        session, reference, window=window, origin=origin, connector=connector,
        router=None, config=None, question="", refresh=None, selected_id=selected_id,
    )


async def _resolve_files(
    session: AsyncSession, reference: ReplyReference, *, window: Window, origin: ContentOrigin,
    connector: object, router: "ModelRouter | None", config: "EffectiveConfig | None", question: str,
    refresh: Refresh | None, selected_id: str | None = None,
) -> ReplyReference:
    if (
        not reference.message
        or not any(a.kind in {"file", "onlinefile", "unknown"} for a in reference.attachments)
        or window.channel != "onebot"
        or window.archived
    ):
        return reference
    mid = reference.message.message_id
    group = group_id_from_window_ref(origin.window_ref)
    items = list(reference.attachments)
    candidates: dict[int, MessageAttachment] = {}
    receiver = origin.receiver_account_ref
    getter = getattr(connector, "fetch_quoted_file", None)
    check = getattr(connector, "recovery_header_matches", None)
    message = await _visible(session, mid, window)
    if not message:
        return replace(reference, message=None, attachments=())
    authorized = await _authorized(session, message.sender_subject_id, window.subject_id)
    shown = reference.attachments[:MAX_QUOTE_ATTACHMENTS_SHOWN]
    scoped = select(MessageAttachment).where(
        MessageAttachment.actor_id == window.actor_id,
        MessageAttachment.window_id == window.id,
        MessageAttachment.message_id == mid,
    )
    file_ids = [a.id for a in shown if a.kind == "file"]
    rows = {
        r.id: r for r in (await session.scalars(scoped.where(MessageAttachment.id.in_(file_ids)))).all()
    } if file_ids else {}
    for number, item in enumerate(shown, start=1):
        if item.kind in {"onlinefile", "unknown"}:
            items[number - 1] = replace(item, read_state="unsupported_type")
        if item.kind != "file":
            continue
        row = rows.get(item.id)
        if row is None:
            items[number - 1] = replace(item, read_state="unavailable")
            continue
        ref = row.platform_ref
        if (
            not receiver
            or ref.get("instance") != origin.connector_instance
            or ref.get("receiver") != receiver
            or getattr(connector, "instance_id", None) != origin.connector_instance
        ):
            items[number - 1] = replace(item, read_state="channel_unavailable")
            continue
        if not authorized:
            items[number - 1] = replace(item, read_state="consent_required")
            continue
        if prior := _prior_failure(row):
            items[number - 1] = replace(item, read_state=prior)
            continue
        try:
            preflight(row.display_name, row.size_bytes)
            if not group or not callable(getter) or not callable(check) or not check(receiver):
                raise AttachmentReadError("channel_unavailable")
        except AttachmentReadError as exc:
            items[number - 1] = replace(item, read_state=exc.state)
            continue
        candidates[number] = row
        # A previously read file still must be selected in *this* turn.
        items[number - 1] = replace(item, read_state="not_requested")

    if not group or not candidates or not callable(getter) or not callable(check):
        return replace(reference, attachments=tuple(items))
    if selected_id is not None:
        selected = frozenset(n for n, row in candidates.items() if row.id == selected_id)
    elif config is not None:
        selected = await choose_quoted_files(
            router, config, question,
            tuple(QuotedFileCandidate(n, row.kind, row.display_name, row.size_bytes) for n, row in candidates.items()),
            allow_implicit=sum(a.kind in {"file", "onlinefile"} for a in reference.attachments) == 1,
        )
    else:
        return replace(reference, attachments=tuple(items))
    deadline = asyncio.get_running_loop().time() + DEADLINE_SECONDS
    # Only a deliberately opened attachment is paged. Quoted previews share the existing budget.
    remaining_chars = MAX_BYTES if selected_id else MAX_CHARS
    for number, candidate in candidates.items():
        if number not in selected or remaining_chars <= 0:
            continue
        item = items[number - 1]
        # Two turns choosing different files should not block each other's read.
        row = await session.scalar(
            scoped.where(MessageAttachment.id == candidate.id)
            .with_for_update(skip_locked=True).execution_options(populate_existing=True)
        )
        if row is None:
            items[number - 1] = replace(item, read_state="unavailable")
            continue
        if prior := _prior_failure(row):
            items[number - 1] = replace(item, read_state=prior)
            continue
        ref = row.platform_ref
        moment = utcnow()
        excerpt = ""
        total = None
        try:
            # Do not rely on pre-model checks for external I/O after a slow choice.
            if not await _visible(session, mid, window):
                return replace(reference, message=None, attachments=())
            if (ref.get("instance") != origin.connector_instance
                    or ref.get("receiver") != receiver or not check(receiver)):
                raise AttachmentReadError("channel_unavailable")
            preflight(row.display_name, row.size_bytes)
            if not await _authorized(session, message.sender_subject_id, window.subject_id):
                raise AttachmentReadError("consent_required")
            async with asyncio.timeout_at(deadline):
                try:
                    raw = await getter(
                        file_id=ref.get("file_id"),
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
                        group_id=group,
                        max_bytes=MAX_BYTES,
                    )
            parsed = read_text(raw, limit=remaining_chars)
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
        # Legacy channel failures predate direct NapCat access and may be retried once.
        reason = "channel_unavailable_direct" if state == "channel_unavailable" else state
        row.read_state, row.read_reason, row.read_at = state, reason, moment
        row.expires_at, row.text_excerpt = moment, None
        items[number - 1] = replace(item, read_state=state, excerpt=excerpt, total_chars=total)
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
