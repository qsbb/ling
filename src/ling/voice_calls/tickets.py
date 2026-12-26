"""A ticket can only bind to its original login or an already live device generation."""

from __future__ import annotations

import secrets
from datetime import timedelta
from typing import Literal

from fastapi import WebSocket
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from ling.api.deps import connection_auth
from ling.api.errors import LingError, forbidden
from ling.api.guards import _origin_problem, require_owner
from ling.contracts.v1 import ErrorCode
from ling.contracts.voice_calls import Bind, CreateCall, Invite, Preview
from ling.infra.db import session_scope
from ling.infra.models import utcnow
from ling.infra.security import hash_token, new_id
from ling.infra.voice_calls import CallOutput, VoiceCall
from ling.kernel.mcp_execution import digest
from ling.voice_calls.access import Target, device, preview_target, private_target

# An invitation only has to cover the socket handshake (audio is prepared before POST).
TICKET_TTL = timedelta(seconds=60)
# A renewable owner lease covers a transient DB hiccup but releases an abandoned window.
LIVE_TTL = timedelta(seconds=30)


def conflict(code: str, message: str) -> LingError:
    return LingError(ErrorCode.conflict, message, status_code=409, detail=code)


async def expire_call(db: AsyncSession, row: VoiceCall, reason: str) -> None:
    """Release an abandoned ticket/call, without replaying media, tools or gestures."""
    if row.ended_at:
        return
    row.ended_at = utcnow()
    row.ticket_digest = ""
    row.reason = reason
    row.status = "ended"
    outputs = await db.scalars(
        select(CallOutput)
        .where(CallOutput.call_id == row.id, CallOutput.state == "open")
        .with_for_update()
    )
    for output in outputs:
        output.state = "unknown"
    await db.flush()


async def issue(db: AsyncSession, target: Target, request: CreateCall | Preview) -> Invite:
    purpose: Literal["call", "preview"] = "call" if isinstance(request, CreateCall) else "preview"
    if isinstance(request, CreateCall):
        if request.profile_ref != target.profile.profile_ref:
            raise conflict("stale_binding", "通话配置已更改，请重新确认处理去向")
        if request.captions and not target.profile.captions_allowed:
            raise forbidden("此设备尚未获准显示字幕")
        if request.input == "pcm" and not target.profile.mic_allowed:
            raise forbidden("当前仅支持手输")
    key = [target.identity_ref, request.request_id]
    await db.execute(select(func.pg_advisory_xact_lock(int(digest(key)[:15], 16))))
    if target.window_id:
        await db.execute(
            select(func.pg_advisory_xact_lock(int(digest(["voice", target.window_id])[:15], 16)))
        )
    existing = await db.scalar(
        select(VoiceCall)
        .where(
            VoiceCall.identity_ref == target.identity_ref,
            VoiceCall.request_id == request.request_id,
        )
        .with_for_update()
    )
    data_digest = digest([target.window_id, target.access.version.id, request.model_dump()])
    now = utcnow()
    if existing:
        if (
            existing.request_digest != data_digest
            or existing.profile_ref != target.profile.profile_ref
        ):
            raise conflict("request_conflict", "本次请求号已经用于其他通话参数")
        if existing.status != "invited" or existing.ended_at or existing.expires_at <= now:
            raise conflict("call_" + existing.status, "这次邀请已使用或过期，请重新拨号")
        row = existing
    else:
        if target.window_id:
            active = await db.scalar(
                select(VoiceCall)
                .where(VoiceCall.window_id == target.window_id, VoiceCall.ended_at.is_(None))
                .with_for_update()
            )
            if active:
                if active.expires_at > now:
                    raise conflict("call_active", "此私聊已经有一通电话，请先挂断")
                await expire_call(db, active, "expired")
        ep = target.endpoint
        row = VoiceCall(
            id=new_id("vc"),
            actor_id=target.access.version.actor_id,
            owner=target.owner,
            persona_id=target.persona_id,
            window_id=target.window_id,
            voice_version=target.access.version.id,
            endpoint=ep.id if ep else None,
            generation=ep.generation if ep else None,
            profile_ref=target.profile.profile_ref,
            identity_ref=target.identity_ref,
            config_revision=target.config.revision,
            grant_revision=target.grant_revision,
            purpose=purpose,
            sample=request.sample if isinstance(request, Preview) else None,
            mic=isinstance(request, CreateCall) and request.input == "pcm",
            captions=isinstance(request, CreateCall) and request.captions,
            request_id=request.request_id,
            request_digest=data_digest,
            created_at=now,
        )
        db.add(row)
    ticket = secrets.token_urlsafe(32)
    row.ticket_digest = hash_token(ticket)
    row.expires_at = now + TICKET_TTL
    await db.flush()
    return Invite(
        call_id=row.id, ticket=ticket, expires_at=row.expires_at.isoformat(), purpose=purpose
    )


async def revalidate(db: AsyncSession, ws: WebSocket, row: VoiceCall) -> Target:
    if row.ended_at or row.expires_at <= utcnow() or row.actor_id != ws.app.state.settings.actor_id:
        raise forbidden("通话已结束或过期")
    if row.endpoint:
        ep = await device(db, ws, row.endpoint)
        target = await private_target(db, ws, ep=ep, frozen=row, mic=row.mic)
    else:
        auth = await connection_auth(ws, db)
        require_owner(auth)
        if _origin_problem(ws, auth):
            raise forbidden("请从当前登录的网页拨号")
        if row.purpose == "preview":
            target = await preview_target(db, ws, auth, row.voice_version)
        else:
            target = await private_target(
                db, ws, auth=auth, window_id=row.window_id, frozen=row, mic=row.mic
            )
    if (row.identity_ref, row.profile_ref, row.owner, row.persona_id, row.voice_version) != (
        target.identity_ref,
        target.profile.profile_ref,
        target.owner,
        target.persona_id,
        target.access.version.id,
    ):
        raise forbidden("通话许可已变更")
    return target


async def bind(ws: WebSocket, message: Bind) -> tuple[VoiceCall, Target]:
    async with session_scope() as db:
        row = await db.get(VoiceCall, message.call_id, with_for_update=True)
        if (
            not row
            or row.status != "invited"
            or not secrets.compare_digest(row.ticket_digest, hash_token(message.ticket))
        ):
            raise forbidden("无效的通话邀请")
        target = await revalidate(db, ws, row)
        row.ticket_digest = ""
        row.status = "bound"
        row.expires_at = utcnow() + LIVE_TTL
        return row, target


async def renew(ws: WebSocket, call_id: str, *, connecting: bool = False) -> Target:
    async with session_scope() as db:
        row = await db.get(VoiceCall, call_id, with_for_update=True)
        if not row or row.status not in ("bound", "connected"):
            raise forbidden("通话已失效")
        target = await revalidate(db, ws, row)
        row.expires_at = utcnow() + LIVE_TTL
        if connecting:
            row.status = "connected"
            row.connected_at = utcnow()
        return target
