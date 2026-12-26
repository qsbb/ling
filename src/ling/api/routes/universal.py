"""Owner management and device-facing frames are disjoint authorization surfaces."""

from __future__ import annotations

import contextlib
import json

from fastapi import APIRouter, Request, Response, WebSocket, WebSocketDisconnect
from sqlalchemy import select

from ling.api.deps import DbSession, SettingsDep
from ling.api.errors import forbidden, invalid
from ling.api.guards import OwnerAuth, OwnerWrite, OwnerWriteAction
from ling.infra.models import LiveSessionRow, Window, utcnow
from ling.infra.security import SecretBox
from ling.universal import runtime
from ling.universal import service as s
from ling.universal.protocol import Grant, Registration, Strict

router = APIRouter(prefix="/universal", tags=["universal"])


def view(ep):
    return dict(
        id=ep.id,
        name=ep.name,
        transport=ep.transport,
        url=ep.url,
        device=ep.device,
        token_set=bool(ep.token),
        ips=ep.ips,
        enabled=ep.enabled,
        version=ep.version,
        generation=ep.generation,
        online=s.live(ep),
        ready=s.live(ep) and ep.ready,
        catalog=ep.catalog,
        snapshot=s.digest([ep.version, ep.generation, ep.catalog]),
    )


def call_view(op, settings):
    data = dict(
        id=op.id,
        endpoint=op.endpoint,
        source=op.source,
        turn_id=op.turn_id,
        state=op.state,
        capability=op.context["name"],
        mode=op.context["mode"],
        created_at=op.created_at,
        expires=op.expires,
    )
    if op.state == "confirm" and op.sealed and op.expires > utcnow():
        data["args"] = json.loads(SecretBox(settings).decrypt(op.sealed))
    if op.evidence:
        data["evidence"] = json.loads(SecretBox(settings).decrypt(op.evidence["sealed"]))[
            "evidence"
        ]
    return data


@router.get("/instances")
async def listing(auth: OwnerAuth, db: DbSession, settings: SettingsDep):
    links = (
        await db.scalars(
            select(s.Endpoint)
            .where(s.Endpoint.actor_id == settings.actor_id, ~s.Endpoint.deleted)
            .order_by(s.Endpoint.name)
        )
    ).all()
    linkmap = {ep.id: ep for ep in links}
    rules = []
    for rule in await db.scalars(select(s.Rule).where(s.Rule.endpoint.in_(linkmap.keys()))):
        valid = True
        try:
            await s.bound(db, linkmap[rule.endpoint], rule)
        except s.Rejected:
            valid = False
        rules.append(
            dict(
                id=rule.id,
                endpoint=rule.endpoint,
                source=rule.source,
                capability=rule.capability,
                policy=rule.policy,
                mode=rule.mode,
                version=rule.version,
                available=valid,
            )
        )
    sources = []
    for w in await db.scalars(
        select(Window)
        .where(
            Window.actor_id == settings.actor_id,
            (
                (Window.subject_id == auth.user.subject_id)
                & ~Window.archived
                & Window.channel.in_(["web", "onebot", "qqbot"])
            )
            | Window.id.in_(
                select(LiveSessionRow.window_id).where(
                    LiveSessionRow.state.in_(["preview", "live"])
                )
            ),
        )
        .order_by(Window.updated_at.desc())
    ):
        if w.visibility in ("subject_private", "window_private") or w.channel == "livestream":
            sources.append(
                dict(id=w.id, name=w.display_name_override or w.title, channel=w.channel)
            )
    calls = await db.scalars(
        select(s.Call)
        .where(s.Call.endpoint.in_(linkmap.keys()))
        .order_by(s.Call.created_at.desc())
        .limit(80)
    )
    return dict(
        instances=[view(ep) for ep in links],
        sources=sources,
        rules=rules,
        calls=[call_view(op, settings) for op in calls],
    )


@router.post("/instances", status_code=201)
async def create(data: Registration, auth: OwnerWrite, db: DbSession, settings: SettingsDep):
    values = data.model_dump(exclude={"version", "token"})
    ep = s.Endpoint(
        id=s.uid(),
        actor_id=settings.actor_id,
        token=SecretBox(settings).encrypt(data.token) if data.token else "",
        **values,
    )
    db.add(ep)
    await db.flush()
    return view(ep)


@router.put("/instances/{key}")
async def edit(
    key: str, data: Registration, auth: OwnerWrite, db: DbSession, settings: SettingsDep
):
    ep = await s.endpoint(db, settings.actor_id, key)
    s.require(ep.version == data.version)
    changed = ep.device != data.device or ep.url != data.url or ep.transport != data.transport
    if changed and ep.token and data.token is None:
        raise invalid("切换地址或设备时请重新填写或清除令牌")
    await s.invalidate(db, ep)
    if changed or data.token is not None or ep.ips != data.ips or not data.enabled:
        await s.revoke_call_grant(db, ep)
    if changed or data.token is not None or ep.ips != data.ips:
        for rule in await db.scalars(select(s.Rule).where(s.Rule.endpoint == ep.id)):
            rule.version += 1
            rule.policy = "off"
            rule.binding = ""
        ep.catalog = {}
    if data.token is not None:
        ep.token = SecretBox(settings).encrypt(data.token) if data.token else ""
    for field, value in data.model_dump(exclude={"version", "token"}).items():
        setattr(ep, field, value)
    ep.version += 1
    return view(ep)


@router.delete("/instances/{key}")
async def remove(
    key: str, version: int, auth: OwnerWriteAction, db: DbSession, settings: SettingsDep
):
    ep = await s.endpoint(db, settings.actor_id, key)
    s.require(ep.version == version)
    await s.invalidate(db, ep, disable=True)
    await s.revoke_call_grant(db, ep)
    for rule in await db.scalars(select(s.Rule).where(s.Rule.endpoint == key)):
        rule.policy = "off"
        rule.binding = ""
        rule.version += 1
    ep.deleted = True
    ep.catalog = {}
    ep.token = ep.url = ep.ips = ""
    return {"deleted": True}


@router.post("/instances/{key}/refresh")
async def refresh(key: str, auth: OwnerWriteAction, db: DbSession, settings: SettingsDep):
    ep = await s.endpoint(db, settings.actor_id, key)
    ep.ready = False
    return view(ep)


@router.put("/instances/{key}/grant")
async def authorize(key: str, data: Grant, auth: OwnerWrite, db: DbSession, settings: SettingsDep):
    ep = await s.endpoint(db, settings.actor_id, key)
    if data.policy != "off":
        s.require(data.snapshot == s.digest([ep.version, ep.generation, ep.catalog]))
        source = await db.get(Window, data.source)
        s.require(
            source and (source.channel == "livestream" or source.subject_id == auth.user.subject_id)
        )
    rule = await s.grant(db, ep, data)
    return {"id": rule.id, "version": rule.version}


class Decision(Strict):
    allow: bool


@router.post("/instances/{key}/calls/{oid}")
async def decide(
    key: str, oid: str, data: Decision, auth: OwnerWrite, db: DbSession, settings: SettingsDep
):
    ep = await s.endpoint(db, settings.actor_id, key)
    op = await db.get(s.Call, oid)
    if not op or op.endpoint != key or op.state not in (*s.PENDING, *s.SENT):
        raise invalid("操作已结束或不存在")
    if not data.allow:
        s.stop(op, ep)
    else:
        s.require(op.state == "confirm")
        await s.current(db, settings, ep, op)
        op.state = "queued"
    return call_view(op, settings)


@router.post("/{key}/frames")
async def frames(request: Request, key: str):
    raw = bytearray()
    async for piece in request.stream():
        raw.extend(piece)
        if len(raw) > runtime.MAX_FRAME:
            raise invalid("设备报文过大")
    try:
        data = runtime.decode(raw)
        if data.get("type") == "hello":
            return await runtime.open_link(
                request.app.state.settings, key, data, conn=request, transport="poll"
            )
        return await runtime.dispatch(
            request.app, key, request.headers.get("x-ling-link", ""), data, conn=request
        )
    except s.Rejected as exc:
        raise forbidden(str(exc)) from exc
    except (ValueError, RecursionError, TypeError) as exc:
        raise invalid("设备报文不符合协议") from exc


@router.get("/{key}/audio/{oid}")
async def audio(key: str, oid: str, request: Request, db: DbSession, settings: SettingsDep):
    from ling.capabilities.voice_reply import VoiceReplyService
    from ling.domains.media.assets import AssetError
    from ling.domains.media.exports import ExportDenied

    try:
        ep = await s.endpoint(db, settings.actor_id, key)
        runtime.check_access(ep, settings, request)
        s.connected(ep, request.headers.get("x-ling-link", ""))
        op = await db.get(s.Call, oid)
        if not op:
            raise s.Rejected("没有此操作")
        s.require(
            op.endpoint == key
            and op.state in ("sent", "accepted", "started")
            and op.context.get("audio")
            and op.context["mode"] == "mirror"
        )
        await s.current(db, settings, ep, op)
        msg = await s.audio_message(db, op)
        s.require(msg and s.digest([msg.id, msg.audio_asset_id]) == op.context["audio"])
        media = VoiceReplyService(db, settings=settings).media
        view = await media.view_for_window(
            msg.audio_asset_id, requester_actor=ep.actor_id, requester_window=op.source
        )
        s.require(
            view.kind == "audio" and view.purpose == "tts_output" and view.message_id == msg.id
        )
        data = await media.read_for_window(
            msg.audio_asset_id, requester_actor=ep.actor_id, requester_window=op.source
        )
        return Response(
            data, media_type=view.mime_type, headers={"Cache-Control": "private, no-store"}
        )
    except (s.Rejected, AssetError, ExportDenied) as exc:
        raise forbidden("此操作没有可用的语音") from exc


@router.websocket("/{key}/ws")
async def socket(ws: WebSocket, key: str):
    await ws.accept()
    try:
        await runtime.socket_loop(ws.app, key, ws.receive_text, ws.send_text, conn=ws)
    except (WebSocketDisconnect, ValueError, TimeoutError, OSError, TypeError, RecursionError):
        pass
    finally:
        with contextlib.suppress(WebSocketDisconnect, RuntimeError, OSError):
            await ws.close(1008)
