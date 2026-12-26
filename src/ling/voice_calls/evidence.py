"""Short-lived transactions for speech accounting, disjoint from model and transport waits."""

from __future__ import annotations

from sqlalchemy import update
from sqlalchemy.ext.asyncio import AsyncSession

from ling.infra.db import session_scope
from ling.infra.models import utcnow
from ling.infra.security import SecretBox
from ling.infra.voice_calls import CallInput, CallOutput, CallVoiceVersion, VoiceCall
from ling.models.quota import TokenQuotaStore
from ling.ports.speech import SpeechUsage
from ling.voice_calls.playback import Output


async def record_usage(
    call_id: str,
    provider_id: str,
    quota: TokenQuotaStore,
    operation: str,
    usage: SpeechUsage,
    *,
    complete: bool,
) -> None:
    tokens = (usage.input_tokens or 0) + (usage.output_tokens or 0)
    unknown = not complete or usage.usage_source == "unknown"
    if operation == "tts":
        await quota.record(
            provider_id, tokens, profile="realtime.voice", prompt_tokens=usage.input_tokens or 0
        )
    async with session_scope() as db:
        await db.execute(
            update(VoiceCall)
            .where(VoiceCall.id == call_id)
            .values(
                asr_seconds=VoiceCall.asr_seconds + int(usage.audio_seconds or 0),
                tts_tokens=VoiceCall.tts_tokens + tokens,
                unconfirmed_charges=VoiceCall.unconfirmed_charges + int(unknown),
            )
        )


async def begin(call_id: str, output: Output) -> None:
    async with session_scope() as db:
        db.add(
            CallOutput(
                call_id=call_id,
                output_id=output.id,
                kind=output.kind,
                input_id=output.input_id,
                listen_id=output.listen_id,
                turn_id=output.turn_id,
                attempt=output.attempt,
            )
        )


async def attach_turn(
    db: AsyncSession,
    call_id: str,
    output: Output,
    source: str,
    turn_id: str,
    attempt: int,
) -> None:
    if not output.input_id:
        raise ValueError("a user turn requires an input")
    row = await db.get(CallOutput, (call_id, output.id), with_for_update=True)
    if not row or row.state != "open" or row.turn_id:
        raise ValueError("inactive call attempt")
    db.add(
        CallInput(
            call_id=call_id,
            input_id=output.input_id,
            source=source,
            turn_id=turn_id,
            attempt=attempt,
        )
    )
    row.turn_id = output.turn_id = turn_id
    row.attempt = output.attempt = attempt


async def checkpoint(box: SecretBox, call_id: str, output: Output) -> None:
    """No private transcript for a preview. Never checkpoint unplayed text."""
    if output.kind == "preview":
        return
    async with output.writing:
        end = output.confirmed
        if end <= output.persisted:
            return
        progress = output.played
        sealed = box.encrypt(output.text)
        async with session_scope() as db:
            await db.execute(
                update(CallOutput)
                .where(
                    CallOutput.call_id == call_id,
                    CallOutput.output_id == output.id,
                    CallOutput.state == "open",
                    CallOutput.confirmed_until < end,
                )
                .values(played_until=progress, confirmed_until=end, sealed_prefix=sealed)
            )
        output.persisted = end


async def settle(
    db: AsyncSession,
    call_id: str,
    output: Output,
    *,
    message_id: str | None = None,
) -> bool:
    """Call with the transaction creating the visible actor message, if any."""
    evidence = await db.get(
        CallOutput, (call_id, output.id), with_for_update=True, populate_existing=True
    )
    if not evidence or evidence.state != "open":
        return False
    played = output.result()
    evidence.played_until = played.played_until
    evidence.confirmed_until = played.confirmed_until
    evidence.state = played.state
    evidence.message_id = message_id
    evidence.sealed_prefix = ""
    if output.kind == "preview" and played.state == "completed" and played.confirmed_until:
        call = await db.get(VoiceCall, call_id)
        if call and not call.ended_at:
            await db.execute(
                update(CallVoiceVersion)
                .where(
                    CallVoiceVersion.id == call.voice_version,
                    CallVoiceVersion.revoked_at.is_(None),
                )
                .values(previewed_at=utcnow())
            )
    return True
