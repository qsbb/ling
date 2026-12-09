"""Resolve non-file evidence by attachment, not by recency in the window."""

from __future__ import annotations

import asyncio
from dataclasses import replace

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from ling.contracts.v1 import InteractionEnvelope
from ling.domains.conversation.service import ConversationService, QuoteAttachment, ReplyReference
from ling.domains.media.describe import VIDEO_PROFILE, VISION_PROFILE, MediaDescriber
from ling.domains.media.errors import MediaDescribeError
from ling.domains.media.service import MediaEvidenceService
from ling.domains.media.video import short_ref_for
from ling.infra.asr_jobs import AsrJob
from ling.infra.models import MediaReadJob, MessageAttachment, Window
from ling.infra.security import SecretBox
from ling.kernel.onebot_group_pilot import current_worker_source
from ling.kernel.quote_resolver import ContentOrigin, _authorized, _visible
from ling.ports.channel import ChannelError
from ling.ports.speech import SpeechError

_KINDS = {"image", "emoji", "audio", "video", "forward"}
_MAX_ITEMS = 8
_MAX_CHARS = 2400
_QUOTED_FORWARD_CHARS = 16_000


def _excerpt(a: QuoteAttachment, prefix: str, text: str, budget: int) -> QuoteAttachment:
    full = prefix + text
    return replace(a, read_state="readable", excerpt=full[:budget], total_chars=len(full))


async def _voice_result(
    db: AsyncSession,
    *,
    actor: str,
    window: str,
    message_id: str,
    author: str,
    evidence_id: str,
    source_event: str,
    namespace: str,
) -> tuple[str, str]:
    # Only automatic inbound jobs with a committed source; never an editable studio draft.
    jobs = (
        await db.scalars(
            select(AsrJob)
            .where(
                AsrJob.actor_id == actor,
                AsrJob.window_id == window,
                AsrJob.subject_id == author,
                AsrJob.mode == "send",
                AsrJob.source_message_id == message_id,
                AsrJob.payload["envelope"]["connector_instance"].as_string() == namespace,
                AsrJob.payload["envelope"]["external_event_id"].as_string() == source_event,
            )
            .order_by(AsrJob.queued_at.desc())
            .limit(4)
        )
    ).all()
    for job in jobs:
        audio = job.payload.get("audio")
        if not isinstance(audio, list):
            continue
        # ASR job.text may have fallback/caption text or multiple voices.
        # Per-item recognition is the only item whose origin we can assert here.
        for i, item in enumerate(audio):
            if not isinstance(item, dict) or item.get("evidence_id") != evidence_id:
                continue
            if job.state in {"queued", "running"}:
                return "pending", ""
            results = (job.result or {}).get("audio", [])
            if job.state == "succeeded" and isinstance(results, list) and i < len(results):
                piece = results[i]
                if (
                    isinstance(piece, dict)
                    and isinstance(piece.get("text"), str)
                    and piece["text"].strip()
                ):
                    return "readable", piece["text"].strip()
            return "failed", ""
    return "not_requested", ""


async def prepare_media_quote(
    session: AsyncSession,
    *,
    reference: ReplyReference,
    window: Window,
    actor_id: str,
    envelope: InteractionEnvelope,
    addressed: bool,
    connector: object,
    router: object | None = None,
    config_reader=None,
) -> ReplyReference:
    """Read only the authorized target of an already selected reply. Never post or create a turn."""
    if (
        not addressed
        or not reference.message
        or envelope.reply_to != reference.platform_id
        or not any(a.kind in _KINDS for a in reference.attachments)
    ):
        return reference
    return await read_target_media(
        session, reference=reference, window=window, actor_id=actor_id,
        origin=ContentOrigin(envelope.connector_instance, envelope.receiver_account_ref, envelope.window_ref),
        connector=connector, router=router, config_reader=config_reader,
    )


async def current_media_source(session, window, message_id, origin: ContentOrigin) -> bool:
    if window.visibility != "subject_private":
        return await current_worker_source(session, window, message_id)
    # Private messages do not have group-recovery receipts. Verify this message's own
    # account/peer/namespace proof instead, even when the connector also hosts bound groups.
    from ling.kernel.qq_viewport import QQViewport

    if not origin.receiver_account_ref or window.platform_reference != origin.window_ref:
        return False
    view = QQViewport(window.id, window.actor_id, origin.connector_instance, origin.receiver_account_ref)
    return await view.source(session, message_id) is not None


async def read_target_media(
    session: AsyncSession, *, reference: ReplyReference, window: Window, actor_id: str,
    origin: ContentOrigin, connector: object, router: object | None = None, config_reader=None,
    explicit_open: bool = False, detail: bool = False,
    asr_secret_box: SecretBox | None = None, asr_timezone: str | None = None,
) -> ReplyReference:
    """Read the exact scoped media objects already chosen by an existing, lawful caller."""
    if reference.message is None:
        return reference
    blank = replace(reference, attachments=(), message=None, voice_text="", voice_note=None)
    namespace, receiver = origin.connector_instance, origin.receiver_account_ref
    if (
        window.channel != "onebot"
        or window.actor_id != actor_id
        or window.archived
        or window.platform_reference != origin.window_ref
        or not receiver
        or getattr(connector, "instance_id", None) != namespace
    ):
        return blank
    conv = ConversationService(session, actor_id=actor_id)
    message_id = reference.message.message_id
    media = MediaEvidenceService(session, actor_id=actor_id)

    async def visible() -> bool:
        matches = getattr(connector, "recovery_header_matches", None)
        if callable(matches) and not matches(receiver):
            return False
        if not await _visible(session, message_id, window) or not await current_media_source(
            session, window, message_id, origin
        ):
            return False
        m = await conv.quoted_message(window.id, reference.platform_id)
        return bool(
            m and m.message_id == message_id and m.retracted_at is None and m.role == "user"
        )

    if not await visible():
        return blank
    author = reference.message.sender_subject_id
    has_forward = any(item.kind == "forward" for item in reference.attachments)
    deadline = asyncio.get_running_loop().time() + (26 if explicit_open or has_forward else 6)
    budget = _MAX_CHARS
    results = []
    for i, item in enumerate(reference.attachments):
        if item.kind not in _KINDS or i >= _MAX_ITEMS or budget <= 0:
            results.append(item)
            continue
        row = await session.scalar(
            select(MessageAttachment).where(
                MessageAttachment.id == item.id,
                MessageAttachment.kind == item.kind,
                MessageAttachment.message_id == message_id,
                MessageAttachment.window_id == window.id,
                MessageAttachment.actor_id == actor_id,
            )
        )
        if (
            row is None
            or row.platform_ref.get("instance") != namespace
            or row.platform_ref.get("receiver") != receiver
        ):
            return blank
        prepared = replace(item, read_state="not_requested", excerpt="", total_chars=None)
        if not author or not await _authorized(session, author, window.subject_id):
            results.append(replace(prepared, read_state="consent_required"))
            continue
        evidence = (
            await media.get(row.evidence_id, window_id=window.id, require_authorization=True)
            if row.evidence_id
            else None
        )
        if evidence and (evidence.subject_id != author or evidence.kind != item.kind):
            return blank
        try:
            if item.kind == "forward":
                # A selected card is an Open, not the inbound 20-node preview.
                open_forward = getattr(connector, "_open_forward", None)
                conf = getattr(connector, "_config", None)
                fid = row.platform_ref.get("file_id")
                if not getattr(conf, "forward_parse_enabled", False) or not callable(open_forward):
                    prepared = replace(prepared, read_state="channel_unavailable")
                elif isinstance(fid, str) and 0 < len(fid) <= 256:
                    async with asyncio.timeout_at(deadline):
                        block = await open_forward(fid)
                    if block.startswith("[合并转发记录(共"):
                        if explicit_open:
                            prepared = _excerpt(prepared, "", block, len(block))
                        else:
                            # Inline quotes have a finite context budget. Preserve the true length,
                            # so a larger card remains a partial observation, not "fully read".
                            prepared = _excerpt(prepared, "", block, max(budget, _QUOTED_FORWARD_CHARS))
                    else:
                        prepared = replace(prepared, read_state="unavailable")
            elif evidence is None:
                prepared = replace(prepared, read_state="unavailable")
            elif item.kind == "audio":
                state, words = await _voice_result(
                    session,
                    actor=actor_id,
                    window=window.id,
                    message_id=message_id,
                    author=author,
                    evidence_id=evidence.evidence_id,
                    source_event=f"{receiver}:{reference.platform_id}",
                    namespace=namespace,
                )
                if (explicit_open and state == "not_requested" and config_reader is not None
                        and asr_secret_box is not None
                        and callable(getattr(connector, "fetch_media", None))):
                    from ling.kernel.qq_voice_open import listen_to_voice

                    async with asyncio.timeout_at(deadline):
                        state, words = await listen_to_voice(
                            session, window=window, evidence=evidence, author=author, message_id=message_id,
                            fetch=connector.fetch_media, visible=visible,  # type: ignore[attr-defined]
                            config=await config_reader.effective(),
                            secret_box=asr_secret_box, timezone=asr_timezone,
                        )
                prepared = (
                    _excerpt(prepared, "语音转写：", words, budget)
                    if words
                    else replace(prepared, read_state="no_transcript" if explicit_open and state == "not_requested"
                                 else state)
                )
            elif evidence.description:
                mark = (
                    "已有视频描述（不是本轮观看证明）：" if explicit_open and item.kind == "video" else
                    "视觉模型的推断：" if evidence.description_origin == "model_inference" else "已有描述："
                )
                prepared = _excerpt(prepared, mark, evidence.description, budget)
            elif evidence.describe_failed_at is not None:
                prepared = replace(prepared, read_state="failed")
            elif item.kind == "video":
                job_state = await session.scalar(
                    select(MediaReadJob.state)
                    .where(
                        MediaReadJob.actor_id == actor_id,
                        MediaReadJob.window_id == window.id,
                        MediaReadJob.evidence_id == evidence.evidence_id,
                    )
                    .order_by(MediaReadJob.requested_at.desc())
                    .limit(1)
                )
                mark = short_ref_for(evidence.evidence_id)
                if (explicit_open and job_state not in {"running", "pending"} and router is not None
                        and config_reader is not None and callable(getattr(connector, "fetch_media", None))):
                    from functools import partial

                    from ling.domains.media.watch import VideoWatchService, video_quota_denial

                    config = await config_reader.effective()
                    binding = config.resolve_profile(VIDEO_PROFILE)
                    if not binding.usable or not binding.enabled:
                        results.append(replace(prepared, read_state="channel_unavailable"))
                        continue

                    original_media_ref = evidence.media_ref

                    async def fetch_video(ref: str, original_ref: str = original_media_ref):
                        if ref != original_ref or not await visible():
                            raise ValueError("original video unavailable")
                        data = await connector.fetch_media(ref)  # type: ignore[attr-defined]
                        if not await visible():
                            raise ValueError("original video unavailable")
                        return data

                    describer = MediaDescriber(
                        service=media, fetch_media=fetch_video, router=router, config_reader=config_reader,
                    )
                    watch = VideoWatchService(
                        session, actor_id=actor_id, describer=describer, enforce_slot=True,
                        quota_denial=partial(video_quota_denial, config_reader=config_reader,
                                             quota=getattr(router, "quota", None), profile=VIDEO_PROFILE),
                    )
                    # Preserve the one shared media slot and budget, and make the
                    # result distinguish sampled/available evidence from a full playback.
                    async with asyncio.timeout_at(deadline):
                        seen = await watch.watch(window_id=window.id, refs=[mark], mode="native" if detail else "frames")
                    if seen.ok and seen.evidence_ids == [evidence.evidence_id]:
                        prepared = _excerpt(
                            prepared, "按需视频预览（可能只是抽帧，不代表看完或听到音轨）：", seen.observed, budget,
                        )
                    else:
                        prepared = replace(prepared, read_state=seen.denied_kind or "unavailable")
                else:
                    prepared = replace(
                        prepared,
                        display_name=f"短号 {mark}",
                        read_state=(
                            "pending" if job_state in {"running", "pending"} else
                            "failed" if job_state else "not_requested"
                        ),
                    )
            elif (
                router is not None
                and config_reader is not None
                and callable(getattr(connector, "fetch_media", None))
            ):
                async with asyncio.timeout_at(deadline):
                    config = await config_reader.effective()
                    profile = config.resolve_profile(VISION_PROFILE)
                    if profile.usable and profile.enabled and not config.test_mode:
                        # Gate immediately before download, and again before the vision call via MediaDescriber.
                        async def fetch(ref: str):
                            if not await visible():
                                raise ValueError("quote source unavailable")
                            data = await connector.fetch_media(ref)  # type: ignore[attr-defined]
                            if not await visible():
                                raise ValueError("quote source unavailable")
                            return data

                        describer = MediaDescriber(
                            service=media,
                            fetch_media=fetch,
                            router=router,
                            config_reader=config_reader,
                        )
                        try:
                            async with session.begin_nested():
                                result = await describer.describe_one(evidence)
                                if not await visible():
                                    raise LookupError("original was removed")
                        except LookupError:
                            return blank
                        prepared = _excerpt(prepared, "视觉模型的推断：", result, budget)
                    elif explicit_open:
                        prepared = replace(prepared, read_state="vision_unavailable")
        except (TimeoutError, MediaDescribeError, SpeechError, ChannelError):
            prepared = replace(prepared, read_state="failed", excerpt="", total_chars=None)

        if not await visible():
            return blank
        if prepared.excerpt and (
            not await _authorized(session, author, window.subject_id)
            or (
                evidence is not None
                and not await media.get(
                    evidence.evidence_id, window_id=window.id, require_authorization=True
                )
            )
        ):
            prepared = replace(
                prepared, read_state="consent_required", excerpt="", total_chars=None
            )
        budget -= min(_MAX_CHARS, len(prepared.excerpt))
        results.append(prepared)
    return replace(reference, attachments=tuple(results))
