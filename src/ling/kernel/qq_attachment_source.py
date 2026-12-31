"""Renew one expiring locator from the same receiver's exact native message."""
from __future__ import annotations

from collections.abc import Awaitable, Callable

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from ling.contracts.v1 import InputAttachment, InteractionEnvelope
from ling.domains.media.chat_video import fetch_video_file
from ling.infra.models import IdempotencyKey, Message, MessageAttachment, Window
from ling.infra.platform_messages import FOCUSED_ACCOUNT_KEY, PLATFORM_MESSAGE_ID_SCOPE
from ling.infra.platform_window import split_window_ref
from ling.ports.channel import AttachmentReadError, ChannelError


async def renewed_attachment(
    db: AsyncSession, connector, window: Window, row: MessageAttachment,
) -> InputAttachment | None:
    ref = row.platform_ref
    parts = split_window_ref(window.platform_reference)
    account = ref.get("receiver")
    if (not parts or parts[0] != ref.get("instance") or not account
            or not callable(getattr(connector, "original_message", None))
            or not connector.recovery_header_matches(account)):
        return None
    message = await db.get(Message, row.message_id, populate_existing=True)
    if (not message or message.role != "user" or message.window_id != window.id
            or message.retracted_at or message.recalled_at or message.memory_hidden_at):
        return None
    marks = {key: value for key, value in await db.execute(select(IdempotencyKey.scope, IdempotencyKey.result_ref).where(
        IdempotencyKey.key == row.message_id,
        IdempotencyKey.scope.in_((PLATFORM_MESSAGE_ID_SCOPE, FOCUSED_ACCOUNT_KEY)),
    ))}
    mid = marks.get(PLATFORM_MESSAGE_ID_SCOPE)
    sender = marks.get(FOCUSED_ACCOUNT_KEY) if parts[1] == "group" else parts[2]
    if not mid or not sender or not mid.removeprefix("-").isdecimal():
        return None
    await db.commit()
    try:
        raw = await connector.original_message(mid)
        if (not isinstance(raw, dict) or str(raw.get("message_id")) != mid
                or str(raw.get("self_id", account)) != account or raw.get("message_type") != parts[1]
                or (parts[1] == "private" and raw.get("group_id"))
                or str(raw.get("user_id")) != sender or raw.get("recalled") or raw.get("is_recalled")
                or raw.get("deleted") or raw.get("post_type", "message") != "message"
                or (isinstance(raw.get("sender"), dict) and str(raw["sender"].get("user_id", sender)) != sender)
                or (message.platform_event_at and raw.get("time") != int(message.platform_event_at.timestamp()))):
            return None
        source = connector.normalize_recovery({**raw, "post_type": "message", "self_id": account})
    except (ChannelError, TypeError, ValueError, OverflowError, TimeoutError):
        return None
    if (not isinstance(source, InteractionEnvelope) or source.receiver_account_ref != account
            or source.account_ref != sender or source.window_ref != window.platform_reference
            or source.external_event_id != f"{account}:{mid}" or not 0 <= row.ordinal < len(source.attachments)):
        return None
    fresh = source.attachments[row.ordinal]
    if (fresh.kind != row.kind or fresh.segment_type != ref.get("segment_type")
            or (row.size_bytes and fresh.size_bytes and row.size_bytes != fresh.size_bytes)
            or (row.kind == "file" and (row.display_name != fresh.display_name or row.size_bytes != fresh.size_bytes))
            or (not message.platform_event_at and (not ref.get("file_id") or fresh.file_id != ref["file_id"]))):
        return None
    return fresh


async def group_video(
    db: AsyncSession, connector, window: Window, row: MessageAttachment, group: str,
    *, recheck: Callable[[], Awaitable[None]] | None = None,
) -> tuple[bytes, str]:
    """Only an expired file ID permits one lookup of the same message and ordinal."""
    ref, name, size = dict(row.platform_ref), row.display_name, row.size_bytes
    try:
        return await fetch_video_file(connector, group=group, ref=ref, name=name, size=size)
    except AttachmentReadError as exc:
        if exc.state != "expired":
            raise
        fresh = await renewed_attachment(db, connector, window, row)
        if not fresh or not fresh.file_id or fresh.file_id == ref.get("file_id"):
            raise
        if recheck:
            await recheck()
        return await fetch_video_file(
            connector, group=group, ref={**ref, "file_id": fresh.file_id}, name=name, size=size,
        )
