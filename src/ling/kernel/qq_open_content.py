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
from ling.infra.models import MessageAttachment, Window
from ling.kernel.onebot_group_pilot import current_worker_source
from ling.kernel.quote_media import read_target_media
from ling.kernel.quote_resolver import (
    ContentOrigin,
    _visible,
    open_selected_file,
    recheck_quote_content,
)
from ling.kernel.visibility import group_id_from_window_ref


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


async def open_content(
    session: AsyncSession, *, window: Window, receiver_account_ref: str, connector: object,
    platform_message_id: str, attachment_id: str, router: object | None = None,
    config_reader=None, detail: bool = False,
) -> OpenedContent:
    """Read a viewport-selected target without initiating a second reading-intent model call."""
    blank = OpenedContent("unknown", "unavailable", platform_message_id, attachment_id)
    group = group_id_from_window_ref(window.platform_reference)
    instance = getattr(connector, "instance_id", None)
    check = getattr(connector, "recovery_header_matches", None)
    if (not instance or not receiver_account_ref or not callable(check) or not check(receiver_account_ref)
            or not group or window.channel != "onebot" or window.archived or window.contact_unavailable
            or window.visibility != "group_scope" or window.platform_reference != f"{instance}:group:{group}"):
        return blank
    conv = ConversationService(session, actor_id=window.actor_id)
    message = await conv.quoted_message(window.id, platform_message_id)
    if (message is None or message.role != "user" or message.retracted_at or not message.sender_subject_id
            or not await current_worker_source(session, window, message.message_id)
            or not await _visible(session, message.message_id, window)):
        return blank
    row = await session.scalar(select(MessageAttachment).where(
        MessageAttachment.id == attachment_id, MessageAttachment.message_id == message.message_id,
        MessageAttachment.window_id == window.id, MessageAttachment.actor_id == window.actor_id,
    ).execution_options(populate_existing=True))
    if (not row or row.platform_ref.get("instance") != instance
            or row.platform_ref.get("receiver") != receiver_account_ref):
        return blank
    item = QuoteAttachment(row.id, row.kind, row.display_name, row.size_bytes)
    ref = ReplyReference(platform_message_id, message, attachments=(item,))
    origin = ContentOrigin(instance, receiver_account_ref, window.platform_reference)
    if row.kind == "file":
        result = await open_selected_file(
            session, ref, window=window, origin=origin, connector=connector, selected_id=row.id,
        )
    elif row.kind in {"image", "emoji", "audio", "video", "forward"}:
        result = await read_target_media(
            session, reference=ref, window=window, actor_id=window.actor_id, origin=origin,
            connector=connector, router=router, config_reader=config_reader,
        )
    else:
        return replace(blank, kind=row.kind, state="unsupported_type", message_id=message.message_id)
    result = await recheck_quote_content(session, result, window_id=window.id, actor_id=window.actor_id)
    if (not result.message or len(result.attachments) != 1 or result.attachments[0].id != attachment_id
            or not check(receiver_account_ref) or not await current_worker_source(session, window, message.message_id)):
        return blank
    opened = result.attachments[0]
    state = "unavailable" if opened.read_state == "not_requested" else opened.read_state
    return OpenedContent(row.kind, state, platform_message_id, attachment_id, message.message_id,
                         message.sender_subject_id, opened.excerpt if state == "readable" else "", opened.total_chars)
