"""Execute an Open action against a particular visible OneBot message object, not a URL.

The caller supplies a target resolved from its current viewport. Both the local message and the
attachment are independently resolved here. The returned body is an ephemeral observation, not
a chat message, an instruction, a memory claim or a delivery receipt.
"""
from __future__ import annotations

from dataclasses import dataclass, field, replace

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from ling.domains.conversation.service import ConversationService, QuoteAttachment, ReplyReference
from ling.domains.media.chat_video import video_file
from ling.domains.media.routing import VISUAL_KINDS, use_dialogue_original
from ling.infra.models import MessageAttachment, Window
from ling.infra.platform_window import split_window_ref
from ling.infra.security import SecretBox
from ling.kernel.quote_media import current_media_source, read_target_media
from ling.kernel.quote_resolver import (
    ContentOrigin,
    _authorized,
    _visible,
    open_selected_file,
    recheck_quote_content,
)
from ling.ports.model import ChatMessageIn


@dataclass(frozen=True)
class OpenedContent:
    kind: str
    state: str
    platform_message_id: str
    attachment_id: str
    message_id: str = ""
    sender_subject_id: str | None = None
    body: str = field(default="", repr=False)
    total_chars: int | None = None
    original: ChatMessageIn | None = field(default=None, repr=False)


async def open_content(
    session: AsyncSession, *, window: Window, receiver_account_ref: str, connector: object,
    platform_message_id: str, attachment_id: str, router: object | None = None,
    config_reader=None, detail: bool = False, dialogue_original: bool = False,
    asr_secret_box: SecretBox | None = None, asr_timezone: str | None = None,
) -> OpenedContent:
    """Read a viewport-selected target without initiating a second reading-intent model call."""
    blank = OpenedContent("unknown", "unavailable", platform_message_id, attachment_id)
    parts = split_window_ref(window.platform_reference)
    instance = getattr(connector, "instance_id", None)
    check = getattr(connector, "recovery_header_matches", None)
    if (not instance or not receiver_account_ref or not callable(check) or not check(receiver_account_ref)
            or not parts or parts[0] != instance or window.channel != "onebot" or window.archived
            or window.contact_unavailable or window.visibility != ("group_scope" if parts[1] == "group" else "subject_private")):
        return blank
    origin = ContentOrigin(instance, receiver_account_ref, window.platform_reference)
    conv = ConversationService(session, actor_id=window.actor_id)
    message = await conv.quoted_message(window.id, platform_message_id)
    if (message is None or message.role != "user" or message.retracted_at or not message.sender_subject_id
            or not await current_media_source(session, window, message.message_id, origin)
            or not await _visible(session, message.message_id, window)):
        return blank
    row = await session.scalar(select(MessageAttachment).where(
        MessageAttachment.id == attachment_id, MessageAttachment.message_id == message.message_id,
        MessageAttachment.window_id == window.id, MessageAttachment.actor_id == window.actor_id,
    ).execution_options(populate_existing=True))
    if (not row or row.platform_ref.get("instance") != instance
            or row.platform_ref.get("receiver") != receiver_account_ref):
        return blank
    from ling.domains.media.service import CHAT_MEDIA_KINDS

    if parts[1] == "group" and row.kind in CHAT_MEDIA_KINDS and row.evidence_id:
        from ling.kernel.qq_viewport import matches_media_event

        if not await matches_media_event(session, row, receiver_account_ref, platform_message_id):
            return blank
    item = QuoteAttachment(row.id, row.kind, row.display_name, row.size_bytes)
    ref = ReplyReference(platform_message_id, message, attachments=(item,))
    if parts[1] == "private" and row.kind not in VISUAL_KINDS | {"forward", "link"}:
        return blank
    if parts[1] == "group" and video_file(row.kind, row.display_name):
        from ling.kernel.qq_file_video import watch_selected_file

        return await watch_selected_file(
            session, row=row, window=window, origin=origin, connector=connector, router=router,
            config_reader=config_reader, dialogue_original=dialogue_original, platform_id=platform_message_id,
            group=parts[2], author=message.sender_subject_id,
        )
    if (dialogue_original and row.kind in VISUAL_KINDS and config_reader is not None
            and use_dialogue_original(await config_reader.effective(), row.kind)):
        from ling.kernel.qq_direct_media import direct_original

        state, original = await direct_original(session, window=window, connector=connector, row=row,
            origin=origin, message_id=message.message_id, platform_id=platform_message_id,
            author=message.sender_subject_id)
        return OpenedContent(row.kind, state, platform_message_id, attachment_id, message.message_id,
                             message.sender_subject_id, original=original)
    if row.kind == "link":
        from connectors.onebot.message import source_links

        from ling.capabilities.web_read import PublicWebReadError, read_public_page

        link = source_links(message.text or "").get(row.platform_ref.get("file_id", ""))
        empty = replace(blank, kind="link", message_id=message.message_id)
        if not link or link[1] != row.display_name:
            return empty
        if not await _authorized(session, message.sender_subject_id, window.subject_id):
            return replace(empty, state="consent_required")
        try:
            page = await read_public_page(link[0])
        except PublicWebReadError as exc:
            return replace(empty, state=exc.reason)
        if not page.text.strip() or page.text.strip() == page.title.strip():
            return replace(empty, state="no_content")
        # Keep title-only cards out of the aftercare evidence lane, and ask the existing
        # visibility/consent checks again after the anonymous bounded request, as for files.
        result = replace(ref, attachments=(replace(item, read_state="readable",
                         excerpt=page.text, total_chars=len(page.text)),))
    elif row.kind == "file":
        result = await open_selected_file(
            session, ref, window=window, origin=origin, connector=connector, selected_id=row.id,
        )
    elif row.kind in {"image", "emoji", "audio", "video", "forward"}:
        result = await read_target_media(
            session, reference=ref, window=window, actor_id=window.actor_id, origin=origin,
            connector=connector, router=router, config_reader=config_reader, explicit_open=True, detail=detail,
            asr_secret_box=asr_secret_box, asr_timezone=asr_timezone,
        )
    else:
        return replace(blank, kind=row.kind, state="unsupported_type", message_id=message.message_id)
    result = await recheck_quote_content(session, result, window_id=window.id, actor_id=window.actor_id)
    if (not result.message or len(result.attachments) != 1 or result.attachments[0].id != attachment_id
            or not check(receiver_account_ref) or not await current_media_source(session, window, message.message_id, origin)):
        return blank
    opened = result.attachments[0]
    state = "unavailable" if opened.read_state == "not_requested" else opened.read_state
    return OpenedContent(row.kind, state, platform_message_id, attachment_id, message.message_id,
                         message.sender_subject_id, opened.excerpt if state == "readable" else "", opened.total_chars)
