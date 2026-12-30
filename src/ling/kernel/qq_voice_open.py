"""Listen to one selected QQ voice. Use the existing ASR provider and billing, never send."""
from __future__ import annotations

import asyncio
from collections.abc import Awaitable, Callable

from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from ling.domains.media.service import EvidenceView, MediaEvidenceService
from ling.domains.speech.asr_providers import AsrBindingView, build_asr_provider
from ling.domains.speech.audio_input import PreparedAudio, prepare_audio
from ling.domains.speech.transcription import lock_scope
from ling.infra.asr_jobs import AsrCallReservation, AsrJob
from ling.infra.db import session_scope
from ling.infra.models import Window, utcnow
from ling.infra.security import SecretBox, new_id
from ling.models.quota import local_day
from ling.ports.config import EffectiveConfig
from ling.ports.speech import AsrRequest, SpeechCall, SpeechError, SpeechErrorKind
from ling.settings.service import ConfigService


async def listen_to_voice(
    session: AsyncSession, *, window: Window, evidence: EvidenceView, author: str, message_id: str,
    fetch: Callable[[str], Awaitable[tuple[bytes, str]]],
    visible: Callable[[], Awaitable[bool]], config: EffectiveConfig,
    secret_box: SecretBox, timezone: str | None, request_key: str | None = None,
) -> tuple[str, str]:
    """Only the ephemeral returned text may enter the dialog; store billing and outcome, not audio/text."""
    async def secret(provider: str) -> str | None:
        return await ConfigService(session, secret_box).read_secret(provider)

    binding = await build_asr_provider(config, secret_reader=secret)
    if not binding.ok or not binding.capabilities.file_transcription:
        return "no_transcript", ""
    media = MediaEvidenceService(session, actor_id=window.actor_id)

    async def still_visible() -> bool:
        return await visible() and await media.get(
            evidence.evidence_id, window_id=window.id, require_authorization=True,
        ) is not None

    if not await still_visible():
        return "unavailable", ""
    data, _ = await fetch(evidence.media_ref)
    prepared = await prepare_audio(data)
    if prepared.silent:
        return "no_speech", ""

    return await transcribe_once(
        binding, prepared, config=config, timezone=timezone, actor=window.actor_id, author=author,
        scope=window.id, fingerprint=evidence.evidence_id, message_id=message_id,
        request_key=request_key, still_visible=still_visible,
    )


async def transcribe_once(
    binding: AsrBindingView, prepared: PreparedAudio, *, config: EffectiveConfig,
    timezone: str | None, actor: str, author: str, scope: str, fingerprint: str,
    message_id: str | None, request_key: str | None, still_visible: Callable[[], Awaitable[bool]] | None,
) -> tuple[str, str]:
    """Non-delivering ASR. An isolated operation can use its own scope without a chat window."""
    # Keep only the actual usage reservation. Reuse the same provider/day/accounting
    # lock as normal ASR so a read-only listen cannot exceed the published limit.
    job_id = new_id("asr")
    day = local_day(timezone=timezone)
    async with session_scope() as billing:
        # Share the regular ASR worker's two slots and its one-job-per-window rule.
        await lock_scope(billing, "asr:workers")
        active = list((await billing.scalars(select(AsrJob.window_id).where(
            AsrJob.state == "running", AsrJob.lease_until > utcnow(),
        ))).all())
        if len(active) >= 2 or scope in active:
            return "busy", ""
        await lock_scope(billing, f"asr:budget:{binding.provider_id}")
        provider = config.providers[binding.provider_id]
        limit = float(provider.extra.get("asr_daily_seconds") or 0)
        used = await billing.scalar(select(func.sum(AsrCallReservation.seconds)).where(
            AsrCallReservation.provider_id == binding.provider_id, AsrCallReservation.day == day,
        )) or 0
        if limit > 0 and used + prepared.duration_seconds > limit:
            return "quota", ""
        # Check the local source again after waiting for the locks. A retraction
        # before dispatch must not create a billable reservation.
        if still_visible and not await still_visible():
            return "unavailable", ""
        billing.add(AsrJob(
            id=job_id, mode="observe", state="running", submission="suppressed", request_key=request_key or job_id,
            fingerprint=fingerprint, actor_id=actor, window_id=scope,
            subject_id=author, source_message_id=message_id, attempt=1,
            provider_id=binding.provider_id, config_revision=config.revision,
            lease_until=utcnow() + provider.request_lease(), charged_seconds=prepared.duration_seconds,
        ))
        await billing.flush()
        billing.add(AsrCallReservation(
            job_id=job_id, attempt=1, audio_index=0, provider_id=binding.provider_id, day=day,
            seconds=prepared.duration_seconds,
        ))
    # After dispatch a cancellation cannot prove that the call was not billed.
    state = "unknown"
    accepted = False
    try:
        async with asyncio.timeout(provider.timeout_seconds):
            result = await binding.provider.transcribe(
                AsrRequest(binding.model_id, prepared.audio),
                call=SpeechCall(job_id, f"{job_id}:1", scope, None, config.revision),
            )
        if still_visible and not await still_visible():
            return "unavailable", ""
        text = result.text.strip()
        state = "succeeded" if text else "no_speech"
    except SpeechError as exc:
        if exc.kind not in {SpeechErrorKind.timeout, SpeechErrorKind.unavailable}:
            state = "failed"
        raise
    finally:
        async with session_scope() as billing:
            job = await billing.get(AsrJob, job_id, with_for_update=True)
            if job is not None and job.state == "running" and job.attempt == 1:
                accepted = job.lease_until is not None and job.lease_until > utcnow()
                job.state, job.lease_until = state if accepted else "unknown", None
    if not accepted:
        return "unavailable", ""
    return ("readable", text[:2400]) if text else ("no_speech", "")
