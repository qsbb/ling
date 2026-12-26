"""Owner control plane for role voices. Call media has its own authenticated socket."""

from collections.abc import Callable, Coroutine
from typing import Any

from fastapi import APIRouter, Request, Response
from fastapi.exceptions import RequestValidationError
from fastapi.routing import APIRoute
from sqlalchemy import select

from ling.api.deps import ConfigDep, DbSession, SettingsDep
from ling.api.errors import LingError
from ling.api.guards import OwnerAuth, OwnerWrite, OwnerWriteAction
from ling.audit import audit_event
from ling.contracts.v1 import ErrorCode
from ling.contracts.voice_calls import ImportVoice
from ling.infra.models import utcnow
from ling.infra.voice_calls import CallVoiceVersion
from ling.models.bailian_call import ASR_MODEL, SYSTEM_VOICES, TTS_MODEL
from ling.ports.speech import SpeechError, SpeechErrorKind
from ling.settings.call_voices import check_version, get_version, import_voice
from ling.settings.window_policy import lock_dialogue_config


class CallRoute(APIRoute):
    def get_route_handler(self) -> Callable[[Request], Coroutine[Any, Any, Response]]:
        handler = super().get_route_handler()

        async def run(request: Request) -> Response:
            try:
                result = await handler(request)
            except RequestValidationError:
                # FastAPI includes invalid input in its default response, potentially a voice ID.
                raise LingError(
                    ErrorCode.invalid_request, "请检查通话参数和声线授权", status_code=422
                ) from None
            except SpeechError as exc:
                invalid = exc.kind in {
                    SpeechErrorKind.not_configured,
                    SpeechErrorKind.invalid_request,
                }
                raise LingError(
                    ErrorCode.config_invalid if invalid else ErrorCode.provider_unavailable,
                    exc.message,
                    status_code=422 if invalid else 503,
                    detail=exc.kind.value,
                ) from None
            result.headers["Cache-Control"] = "no-store"
            return result

        return run


router = APIRouter(route_class=CallRoute, tags=["voice-calls"])
VOICES = "/settings/speech/call-voices"


def voice_summary(row: CallVoiceVersion) -> dict[str, Any]:
    return {
        "id": row.id,
        "alias": row.alias,
        "source_kind": row.source_kind,
        "provider_id": row.provider_id,
        "created_at": row.created_at,
        "previewed": row.previewed_at is not None,
        "revoked": row.revoked_at is not None,
    }


@router.get(VOICES)
async def list_voices(
    auth: OwnerAuth,
    db: DbSession,
    config: ConfigDep,
    settings: SettingsDep,
) -> dict[str, Any]:
    snapshot = await config.effective()
    rows = await db.scalars(
        select(CallVoiceVersion)
        .where(CallVoiceVersion.actor_id == settings.actor_id)
        .order_by(CallVoiceVersion.created_at.desc())
    )
    voices = []
    for row in rows:
        problem = ""
        try:
            provider = check_version(row, snapshot, preview=True)
            if not provider.has_secret:
                problem = "连接缺少密钥"
        except SpeechError as exc:
            problem = exc.message
        voices.append({**voice_summary(row), "problem": problem})
    return {
        "voices": voices,
        "system_voices": [{"id": k, "name": v} for k, v in SYSTEM_VOICES.items()],
        "tts_model": TTS_MODEL,
        "asr_model": ASR_MODEL,
    }


@router.post(VOICES)
async def add_voice(
    body: ImportVoice,
    request: Request,
    auth: OwnerWrite,
    db: DbSession,
    settings: SettingsDep,
    config: ConfigDep,
) -> dict[str, Any]:
    row = await import_voice(
        db, config, request.app.state.secret_box, settings.actor_id, auth.user.id, body
    )
    audit_event("call_voice_added", actor=auth.user.id, target_type="call_voice", target_id=row.id)
    return voice_summary(row)


@router.delete(VOICES + "/{version}")
async def revoke_voice(
    version: str,
    auth: OwnerWriteAction,
    db: DbSession,
    settings: SettingsDep,
) -> dict[str, Any]:
    await lock_dialogue_config(db)
    row = await get_version(db, settings.actor_id, version, lock=True)
    if row.revoked_at is None:
        row.revoked_at = utcnow()
        row.sealed_voice_id = ""
        await db.flush()
        audit_event(
            "call_voice_revoked", actor=auth.user.id, target_type="call_voice", target_id=row.id
        )
    return voice_summary(row)
