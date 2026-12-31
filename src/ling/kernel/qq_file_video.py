"""A selected QQ group file can be watched without admitting arbitrary files or archiving bytes."""
from __future__ import annotations

from dataclasses import replace

from sqlalchemy.ext.asyncio import AsyncSession

from ling.domains.consent.service import ConsentService
from ling.domains.media import slot
from ling.domains.media.describe import VIDEO_PROFILE, MediaReadError, VisualReader
from ling.domains.media.errors import MediaDescribeError
from ling.domains.media.routing import use_dialogue_original
from ling.domains.media.service import INBOUND_SCOPE
from ling.domains.media.video import VideoReadError
from ling.domains.media.watch import video_quota_denial
from ling.infra.models import MessageAttachment, Window, utcnow
from ling.kernel.qq_attachment_source import group_video
from ling.kernel.qq_direct_media import video_frames
from ling.kernel.qq_open_content import OpenedContent
from ling.kernel.quote_media import current_media_source
from ling.kernel.quote_resolver import ContentOrigin, _visible
from ling.ports.channel import AttachmentReadError, ChannelError


async def watch_selected_file(
    db: AsyncSession, *, row: MessageAttachment, window: Window, origin: ContentOrigin,
    connector, router, config_reader, dialogue_original: bool, platform_id: str, group: str, author: str,
) -> OpenedContent:
    blank = OpenedContent("video", "unavailable", platform_id, row.id, row.message_id, author)
    if not config_reader or not router:
        return replace(blank, state="channel_unavailable")
    config = await config_reader.effective()
    direct = dialogue_original and use_dialogue_original(config, "video")
    binding = config.resolve_profile(VIDEO_PROFILE)
    if not direct and not (binding.usable and binding.enabled):
        return replace(blank, state="channel_unavailable")
    consent = ConsentService(db)
    for person in dict.fromkeys([author, window.subject_id]):
        if person:
            grant = await consent.get(person, INBOUND_SCOPE)
            if grant.granted and (not grant.valid_until or grant.valid_until > utcnow()):
                break
    else:
        return replace(blank, state="consent_required")
    if not direct and await video_quota_denial(config_reader=config_reader, quota=getattr(router, "quota", None),
                                                profile=VIDEO_PROFILE):
        return replace(blank, state="quota")
    ref, name, size, ordinal = dict(row.platform_ref), row.display_name, row.size_bytes, row.ordinal
    route = window.platform_reference
    receiver = origin.receiver_account_ref
    acquired = await slot.acquire(db, actor_id=window.actor_id, window_id=window.id, kind=slot.KIND_VIDEO_WATCH)
    handle = acquired.handle
    await db.commit()
    if not handle:
        return replace(blank, state="busy" if acquired.busy else "unavailable")

    async def recheck() -> None:
        current = await db.get(MessageAttachment, blank.attachment_id, populate_existing=True)
        source = await _visible(db, blank.message_id, window)
        live = await db.get(Window, handle.window_id, populate_existing=True)
        if (not live or live.archived or live.contact_unavailable or live.platform_reference != route
                or not source or source.sender_subject_id != author or not current or current.kind != "file"
                or (current.platform_ref, current.display_name, current.size_bytes, current.ordinal) != (ref, name, size, ordinal)
                or current.message_id != source.id or current.window_id != live.id or current.actor_id != live.actor_id
                or (current.expires_at and current.expires_at <= utcnow())
                or not await current_media_source(db, live, source.id, origin)
                or not await slot.fence_ok(db, handle) or not connector.recovery_header_matches(receiver)
                or not person or await consent.get(person, INBOUND_SCOPE) != grant
                or (grant.valid_until and grant.valid_until <= utcnow())):
            raise AttachmentReadError("unavailable")
        await db.commit()

    try:
        if not await slot.mark_active(db, handle):
            return blank
        await recheck()
        if await connector.verified_recovery_receiver(refresh=True) != receiver:
            return blank
        data, mime = await group_video(db, connector, window, row, group, recheck=recheck)
        if await connector.verified_recovery_receiver(refresh=True) != receiver:
            return blank
        await recheck()
        if direct:
            original = await video_frames(data, mime, platform_id, ordinal)
            await recheck()
            return replace(blank, state="original_attached", original=original)
        reader = VisualReader(router=router, config_reader=config_reader, profile=VIDEO_PROFILE)
        viewed = await reader.read_video(data, mime, mode="frames", recheck=recheck, verified_file=True)
        await recheck()
        return replace(blank, state="readable", body="视频抽帧观察（未听取音轨）：" + viewed.text)
    except AttachmentReadError as exc:
        return replace(blank, state=exc.state)
    except (ChannelError, MediaReadError, MediaDescribeError, VideoReadError, TimeoutError, OSError):
        return replace(blank, state="failed")
    finally:
        await slot.release(db, handle)
        await db.commit()
