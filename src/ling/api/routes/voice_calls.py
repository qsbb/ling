"""Owner control plane for role voices. Call media has its own authenticated socket."""

from collections.abc import Callable, Coroutine
from typing import Any

from fastapi import APIRouter, Request, Response, WebSocket
from fastapi.exceptions import RequestValidationError
from fastapi.routing import APIRoute
from sqlalchemy import select

from ling.api.deps import ConfigDep, DbSession, SettingsDep
from ling.api.errors import LingError
from ling.api.guards import OwnerAuth, OwnerWrite, OwnerWriteAction
from ling.audit import audit_event
from ling.contracts.v1 import ErrorCode
from ling.contracts.voice_calls import CallGrant, CreateCall, ImportVoice, Invite, Preview, Profile
from ling.infra.models import utcnow
from ling.infra.voice_calls import CallVoiceVersion, DeviceCallGrant
from ling.models.bailian_call import ASR_MODEL, SYSTEM_VOICES, TTS_MODEL
from ling.ports.speech import SpeechError, SpeechErrorKind
from ling.settings.call_voices import check_version, get_version, import_voice
from ling.settings.window_policy import lock_dialogue_config
from ling.universal import service as u
from ling.voice_calls.access import (
    Target,
    device,
    grant_call,
    grant_proposal,
    preview_target,
    private_target,
)
from ling.voice_calls.tickets import issue


class CallRoute(APIRoute):
    def get_route_handler(self) -> Callable[[Request], Coroutine[Any, Any, Response]]:
        handler = super().get_route_handler()

        async def run(request: Request) -> Response:
            try:
                result = await handler(request)
            except u.Rejected as exc:
                raise LingError(ErrorCode.forbidden, str(exc), status_code=403) from None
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
    # The console reloads the list as soon as it receives the response.
    await db.commit()
    audit_event("call_voice_added", actor=auth.user.id, target_type="call_voice", target_id=row.id)
    return voice_summary(row)


@router.delete(VOICES + "/{version}")
async def revoke_voice(
    version: str,
    request: Request,
    auth: OwnerWriteAction,
    db: DbSession,
    settings: SettingsDep,
) -> dict[str, Any]:
    await lock_dialogue_config(db)
    row = await get_version(db, settings.actor_id, version, lock=True)
    if row.revoked_at is None:
        row.revoked_at = utcnow()
        row.sealed_voice_id = ""
        await db.commit()
        for media in tuple(request.app.state.voice_calls.values()):
            if media.call.voice_version == row.id:
                media.terminate("revoked")
        audit_event(
            "call_voice_revoked", actor=auth.user.id, target_type="call_voice", target_id=row.id
        )
    return voice_summary(row)


WEB = "/sessions/{window_id}/voice-calls"
DEVICE = "/universal/{key}/voice-calls"
GRANT = "/universal/instances/{key}/call-grant"


async def _issue_invite(
    db: DbSession, target: Target, body: Preview | CreateCall, request: Request
) -> Invite:
    invite = await issue(db, target, body, request.app.state.secret_box)
    # The socket can bind in a separate transaction before HTTP dependency cleanup.
    await db.commit()
    return invite


@router.post(VOICES + "/{version}/preview")
async def preview(
    version: str,
    body: Preview,
    auth: OwnerWrite,
    db: DbSession,
    request: Request,
) -> Invite:
    target = await preview_target(db, request, auth, version)
    return await _issue_invite(db, target, body, request)


@router.get(WEB)
async def web_profile(window_id: str, auth: OwnerAuth, db: DbSession, request: Request) -> Profile:
    try:
        return (await private_target(db, request, auth=auth, window_id=window_id)).profile
    except SpeechError as exc:
        return Profile(available=False, reason=exc.message)


@router.post(WEB)
async def web_call(
    window_id: str,
    body: CreateCall,
    auth: OwnerWrite,
    db: DbSession,
    request: Request,
) -> Invite:
    target = await private_target(
        db, request, auth=auth, window_id=window_id, mic=body.input == "pcm"
    )
    return await _issue_invite(db, target, body, request)


@router.get(DEVICE)
async def device_profile(key: str, db: DbSession, request: Request) -> Profile:
    ep = await device(db, request, key)
    try:
        return (await private_target(db, request, ep=ep)).profile
    except SpeechError as exc:
        return Profile(available=False, reason=exc.message)


@router.post(DEVICE)
async def device_call(
    key: str,
    body: CreateCall,
    db: DbSession,
    request: Request,
) -> Invite:
    ep = await device(db, request, key, lock=True)
    target = await private_target(db, request, ep=ep, mic=body.input == "pcm")
    return await _issue_invite(db, target, body, request)


def describe_grant(row: DeviceCallGrant | None) -> dict[str, Any]:
    return {
        "revision": row.revision if row else 0,
        "enabled": bool(row and row.enabled),
        "captions": bool(row and row.captions),
        "source": row.source if row else None,
        "resource": row.resource if row else None,
    }


@router.get(GRANT)
async def device_grant_view(
    key: str,
    db: DbSession,
    auth: OwnerAuth,
    settings: SettingsDep,
    request: Request,
    source: str | None = None,
) -> dict[str, Any]:
    ep = await u.endpoint(db, settings.actor_id, key, lock=False)
    row = await db.get(DeviceCallGrant, key)
    info = describe_grant(row)
    selected = source or (row.source if row else None)
    info.update(snapshot="none", valid=False, profile=None)
    if selected:
        try:
            proposed, snapshot = await grant_proposal(db, request, auth, ep, selected)
            info.update(
                snapshot=snapshot,
                profile=proposed.profile,
                valid=bool(row and row.enabled and row.binding == proposed.binding),
            )
        except LingError:
            info["profile"] = Profile(available=False, reason="原私聊已失效或不可访问")
        except (u.Rejected, SpeechError) as exc:
            info["profile"] = Profile(available=False, reason=str(exc))
    return info


@router.put(GRANT)
async def save_grant(
    key: str,
    body: CallGrant,
    auth: OwnerWrite,
    db: DbSession,
    request: Request,
) -> dict[str, Any]:
    row = await grant_call(db, request, auth, key, body)
    await db.commit()
    for media in tuple(request.app.state.voice_calls.values()):
        if media.call.endpoint == key and media.call.grant_revision != row.revision:
            media.terminate("revoked")
    audit_event(
        "device_call_grant",
        actor=auth.user.id,
        target_type="device",
        target_id=key,
        attributes={"enabled": row.enabled, "revision": row.revision},
    )
    return describe_grant(row)


@router.websocket("/voice-calls/media")
async def media_socket(ws: WebSocket) -> None:
    from ling.voice_calls.media import run_socket
    from ling.voice_calls.session import LiveCall

    await run_socket(ws, LiveCall)
