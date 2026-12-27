"""Owner control plane and outbound paired computer link."""

from __future__ import annotations

import asyncio
import contextlib
import hmac
from ipaddress import ip_address

from fastapi import APIRouter, Request, Response, WebSocket, WebSocketDisconnect
from fastapi.routing import APIRoute
from sqlalchemy import and_, or_, select
from sqlalchemy.orm import defer

from ling.api.deps import DbSession, SettingsDep
from ling.api.errors import not_found
from ling.api.guards import OwnerAuth, OwnerWrite, OwnerWriteAction
from ling.contracts import computer_use as c
from ling.contracts.model_output import parse_model_json
from ling.domains.desktop import computer_changes, computer_materials
from ling.domains.desktop import computer_use as cu
from ling.domains.desktop import execution as ex
from ling.domains.desktop.service import HEARTBEAT_TTL, lock_device
from ling.infra.db import session_scope
from ling.infra.models import utcnow
from ling.infra.security import hash_token
from ling.kernel import computer_frames, computer_link, computer_use, solitude
from ling.ports.computer_use import ComputerRequest


class ComputerRoute(APIRoute):
    def get_route_handler(self):
        handler = super().get_route_handler()

        async def respond(request: Request) -> Response:
            result = await handler(request)
            if (
                request.headers.get("accept", "").strip().lower() == c.V2_MEDIA
                and result.status_code != 204
            ):
                result.headers["Content-Type"] = c.V2_MEDIA
            return result

        return respond


router = APIRouter(prefix="/desktop", tags=["desktop"], route_class=ComputerRoute)


def negotiate(request: Request, response: Response, *, required: bool = False) -> bool:
    # Keep the same JSON write guard. Explicit Accept opts into the richer projection.
    response.headers["Cache-Control"] = "no-store"
    response.headers["Vary"] = "Accept"
    v2 = request.headers.get("accept", "").strip().lower() == c.V2_MEDIA
    if required and not v2:
        cu.reject("needs_v2", "请使用支持版本核对的电脑任务页面")
    return v2


def project(view: c.RunView, v2: bool) -> c.RunView:
    if not v2:
        view.release = None
    if not v2 and (
        view.check == "artifact"
        or view.review_sources
        or (view.source == "work" and view.check != "value")
        or (view.decision and view.decision.kind == "question")
    ):
        return view.model_copy(
            update={
                "decision": None,
                "artifact": None,
                "summary": "请在新版电脑任务页核对，可在此暂停或停止。",
            }
        )
    return view


async def paired(db, settings):
    device = await lock_device(db, settings.actor_id)
    if not device or not device.token_hash:
        cu.reject("not_paired", "请先配对电脑")
    return device


async def notify(request: Request, db: DbSession) -> None:
    # Local API fast path. A worker or a different replica relies on the next
    # normal heartbeat. A hint has no task data and grants no authority.
    await db.commit()
    wake = getattr(request.app.state, "computer_wake", None)
    if wake:
        wake.set()


def _awaiting_decision():
    return and_(
        cu.Run.state == "waiting",
        cu.Run.decision.is_not(None),
        cu.Run.decision["approved"].as_boolean().is_not(True),
        or_(cu.Run.expires_at.is_(None), cu.Run.expires_at > utcnow()),
    )


@router.get("/computer/attention")
async def attention(
    response: Response, db: DbSession, auth: OwnerAuth, settings: SettingsDep
) -> bool:
    """Navigation only needs a hint. Never project task text or decision previews here."""
    response.headers["Cache-Control"] = "no-store"
    candidates = await db.execute(
        select(cu.Run, cu.Grant)
        .join(cu.Grant)
        .options(defer(cu.Run.decision), defer(cu.Run.evidence))
        .where(
            cu.Run.actor_id == settings.actor_id,
            _awaiting_decision(),
            cu.Grant.owner == auth.user.id,
        )
    )
    rows = candidates.all()
    if not rows:
        return False
    device = await db.get(cu.Device, settings.actor_id)
    if not device:
        return False
    cfg = await solitude.config(db, settings)
    for run, grant in rows:
        if not await computer_use.problem(db, settings, device, run, grant, cfg, allow_paused=True):
            return True
    return False


@router.get("/computer")
async def status(
    request: Request,
    response: Response,
    db: DbSession,
    auth: OwnerAuth,
    settings: SettingsDep,
    focus: c.Ref | None = None,
) -> c.Status:
    v2 = negotiate(request, response)
    device = await lock_device(db, settings.actor_id)
    now = utcnow()
    cfg = await solitude.config(db, settings)
    owned = (
        {g.id: g for g in await cu.grants(db, device) if g.owner == auth.user.id} if device else {}
    )
    link = (device.computer_link or {}) if device else {}
    holding = link.get("observing", {})
    releasing = holding.get("run_id") if holding.get("interrupted") else None
    runs = await db.scalars(
        select(cu.Run)
        .join(cu.Grant)
        .where(
            cu.Run.actor_id == settings.actor_id,
            cu.Grant.owner == auth.user.id,
        )
        .order_by(
            (cu.Run.id == focus).desc(),
            (cu.Run.id == releasing).desc(),
            _awaiting_decision().desc(),
            cu.Run.state == "ended",
            cu.Run.created_at.desc(),
        )
        .limit(20)
    )
    online = bool(device and cu.online(device, now))
    views = []
    for run in runs:
        grant = owned.get(run.grant_id)
        visible = True
        if run.decision and grant:
            visible = not await computer_use.problem(
                db, settings, device, run, grant, cfg, allow_paused=True
            )
        views.append(
            project(
                cu.view(
                    request.app.state.secret_box,
                    run,
                    grant,
                    device=device,
                    visible=visible,
                    focused=v2 and focus == run.id,
                ),
                v2,
            )
        )
    result = c.Status(
        reading_days=(
            cfg.memory.max_retention_days
            if cfg.memory.max_injected_memories and not cfg.memory.records_on_request
            else 0
        )
        if v2
        else None,
        connected=online,
        ready=online and link.get("ready", False),
        taken=online and link.get("taken", False),
        paused=not device or device.paused,
        scope=link.get("scope") if online else None,
        action_model=cu.destination(cfg, cu.ACTION),
        vision_model=cu.destination(cfg, cu.VISION),
        grants=[cu.grant_view(device, g, now, cfg) for g in owned.values()] if device else [],
        runs=views,
    )
    if not v2:
        if result.scope:
            result.scope.artifact = None
            result.scope.project = None
            result.scope.guarded_copy = None
            result.scope.check_region = None
        for item in result.grants:
            if (
                item.scope.artifact
                or item.remember_until
                or ("work" in item.purposes and item.mode != "field")
            ):
                item.scope.artifact = None
                item.scope.project = None
                item.scope.guarded_copy = None
                item.scope.check_region = None
                item.remember_until = None
                item.available, item.reason = False, "needs_v2"
    return result


@router.put("/computer/grants/{key}")
async def grant(
    key: c.Ref,
    body: c.GrantRequest,
    request: Request,
    response: Response,
    db: DbSession,
    auth: OwnerWrite,
    settings: SettingsDep,
) -> c.GrantView:
    device = await paired(db, settings)
    cfg = await solitude.config(db, settings)
    original = await db.get(cu.Grant, key) if body.expected_revision else None
    negotiate(
        request,
        response,
        required=bool(
            (device.computer_link or {}).get("scope", {}).get("artifact")
            or body.remember_until
            or ("work" in body.purposes and body.mode != "field")
            or (
                original
                and original.actor_id == device.actor_id
                and original.owner == auth.user.id
                and (
                    original.policy.get("remember_until")
                    or (
                        "work" in original.policy["purposes"] and original.policy["mode"] != "field"
                    )
                )
            )
        ),
    )
    item = await cu.put_grant(db, device, auth.user.id, key, body, cfg)
    result = cu.grant_view(device, item, utcnow(), cfg)
    if body.expected_revision:
        await notify(request, db)
    return result


@router.delete("/computer/grants/{key}", status_code=204)
async def revoke(
    key: c.Ref, request: Request, db: DbSession, auth: OwnerWriteAction, settings: SettingsDep
) -> Response:
    device = await lock_device(db, settings.actor_id)
    if device:
        await cu.revoke(db, device, auth.user.id, key)
        await notify(request, db)
    return Response(status_code=204)


async def owned_grant(db, actor, owner, key):
    device = await lock_device(db, actor)
    grant = await db.get(cu.Grant, key)
    if (
        not device
        or not grant
        or grant.actor_id != actor
        or grant.owner != owner
        or grant.pairing_rev != device.pairing_rev
        or grant.revoked_at
        or not grant.policy.get("remember_until")
    ):
        raise not_found("没有这份电脑观察授权")
    return device, grant


@router.get("/computer/grants/{key}/readings")
async def readings(
    key: c.Ref,
    request: Request,
    response: Response,
    db: DbSession,
    auth: OwnerAuth,
    settings: SettingsDep,
) -> list[c.ReadingView]:
    negotiate(request, response, required=True)
    _, grant = await owned_grant(db, settings.actor_id, auth.user.id, key)
    return await computer_materials.retained(db, grant)


@router.delete("/computer/grants/{key}/readings/{item}")
async def withdraw_reading(
    key: c.Ref,
    item: c.Ref,
    request: Request,
    response: Response,
    db: DbSession,
    auth: OwnerWriteAction,
    settings: SettingsDep,
) -> c.ReadingRemoval:
    negotiate(request, response, required=True)
    device, grant = await owned_grant(db, settings.actor_id, auth.user.id, key)
    result = await computer_materials.withdraw(db, device, grant, item)
    if result is None:
        raise not_found("没有这条电脑观察")
    await notify(request, db)
    return result


@router.post("/computer/runs", status_code=202)
async def start(
    body: c.NewRun,
    request: Request,
    response: Response,
    db: DbSession,
    auth: OwnerWrite,
    settings: SettingsDep,
) -> c.RunView:
    v2 = negotiate(request, response, required=body.check == "artifact" or body.review_sources)
    device = await paired(db, settings)
    cfg = await solitude.config(db, settings)
    box = request.app.state.secret_box
    binding: dict = {"owner": auth.user.id}
    if body.review_sources:
        binding["review_sources"] = True
    run = await cu.start(
        db,
        device,
        box,
        cfg,
        ComputerRequest(
            source="manual",
            request_id=str(body.request_id),
            grant_id=body.grant_id,
            grant_revision=body.grant_revision,
            goal=body.goal,
            check=body.check,
            binding=binding,
            value=body.value,
        ),
        computer_use.gate(settings, binding),
    )
    result = project(cu.view(box, run, await db.get(cu.Grant, run.grant_id), device=device), v2)
    await notify(request, db)
    return result


async def owned_run(db, actor, owner, key):
    device = await lock_device(db, actor)
    run = await db.get(cu.Run, key)
    item = await db.get(cu.Grant, run.grant_id) if run else None
    if not device or not run or run.actor_id != actor or not item or item.owner != owner:
        raise not_found("没有这项电脑任务")
    return device, run, item


@router.get("/computer/runs/{key}")
async def detail(
    key: c.Ref,
    request: Request,
    response: Response,
    db: DbSession,
    auth: OwnerAuth,
    settings: SettingsDep,
) -> c.RunView:
    v2 = negotiate(request, response)
    device, run, item = await owned_run(db, settings.actor_id, auth.user.id, key)
    visible = not run.decision or not await computer_use.problem(
        db, settings, device, run, item, await solitude.config(db, settings), allow_paused=True
    )
    return project(
        cu.view(
            request.app.state.secret_box, run, item, device=device, visible=visible, focused=v2
        ),
        v2,
    )


@router.post("/computer/runs/{key}/commands")
async def command(
    key: c.Ref,
    body: c.Command,
    request: Request,
    response: Response,
    db: DbSession,
    auth: OwnerWrite,
    settings: SettingsDep,
) -> c.RunView:
    device, run, item = await owned_run(db, settings.actor_id, auth.user.id, key)
    v2 = negotiate(
        request,
        response,
        required=(
            run.check == "artifact"
            or cu.wants_sources(run)
            or (run.source == "work" and run.check != "value")
        )
        and body.kind not in {"pause", "stop"},
    )
    problem = ""
    if body.kind in {"resume", "approve"}:
        problem = await computer_use.problem(
            db, settings, device, run, item, await solitude.config(db, settings)
        )
    await cu.command(db, device, run, body, problem=problem)
    result = project(
        cu.view(request.app.state.secret_box, run, item, device=device, visible=not problem), v2
    )
    await notify(request, db)
    return result


async def change_goal(
    key: str,
    body: c.Revise | c.Answer,
    request: Request,
    response: Response,
    db: DbSession,
    auth: OwnerWrite,
    settings: SettingsDep,
) -> c.RunView:
    device, run, grant = await owned_run(db, settings.actor_id, auth.user.id, key)
    negotiate(request, response, required=run.check == "artifact" or cu.wants_sources(run))
    box = request.app.state.secret_box
    problem = await computer_use.problem(
        db, settings, device, run, grant, await solitude.config(db, settings)
    )
    # Editing a paused manual request neither dispatches work nor returns control.
    # Offline, changed model, withdrawn grant and stale revision still fail closed.
    if (
        isinstance(body, c.Revise)
        and run.state == "paused"
        and problem in {"taken", "unavailable", "paused"}
    ):
        problem = ""
    await computer_changes.change(db, device, run, box, body, problem=problem)
    result = cu.view(box, run, grant, device=device, visible=not problem)
    await notify(request, db)
    return result


@router.post("/computer/runs/{key}/revisions")
async def revise(
    key: c.Ref,
    body: c.Revise,
    request: Request,
    response: Response,
    db: DbSession,
    auth: OwnerWrite,
    settings: SettingsDep,
) -> c.RunView:
    return await change_goal(key, body, request, response, db, auth, settings)


@router.post("/computer/runs/{key}/answers")
async def answer(
    key: c.Ref,
    body: c.Answer,
    request: Request,
    response: Response,
    db: DbSession,
    auth: OwnerWrite,
    settings: SettingsDep,
) -> c.RunView:
    return await change_goal(key, body, request, response, db, auth, settings)


def credential(ws: WebSocket) -> str:
    ex.require(not ws.query_params and len(ws.headers.getlist("authorization")) == 1)
    if ws.url.scheme != "wss":
        ex.require(ws.client and ip_address(ws.client.host).is_loopback)
    method, _, token = ws.headers["authorization"].partition(" ")
    ex.require(method.lower() == "bearer" and len(token) == 43 and token.isascii())
    return hash_token(token)


async def read_json(ws: WebSocket) -> dict:
    return decode(await ws.receive_text())


def decode(text: str) -> dict:
    ex.require(len(text.encode()) <= c.MAX_TEXT_FRAME)
    raw = parse_model_json(text)
    if not isinstance(raw, dict):
        raise ex.Stale
    return raw


async def receive(ws: WebSocket, link: computer_link.Link):
    async with asyncio.timeout(HEARTBEAT_TTL.total_seconds()):
        if link.inbox:
            packet = await ws.receive()
            if packet["type"] == "websocket.disconnect":
                raise WebSocketDisconnect(packet.get("code", 1000))
            if packet.get("bytes") is not None:
                return packet["bytes"], None
            ex.require(isinstance(packet.get("text"), str))
            raw = decode(packet["text"])
        else:
            raw = await read_json(ws)
        kind = raw.get("type")
        if kind == "observation":
            obs = c.Observation.model_validate(raw)
            if link.inbox and obs.watch_id == link.inbox.released:
                # This upload lost a race with a stop. Do not touch the next buffer.
                return obs, None
            pixels = None
            if obs.frame:
                ex.require(
                    link.watch
                    and link.watch.pixels
                    and link.watch.watch_id == obs.watch_id
                    and obs.frame.byte_length <= link.max_bytes
                    and obs.frame.local == link.watch.local_frame
                )
                if not obs.frame.local and not link.inbox:
                    pixels = await ws.receive_bytes()
            if link.inbox:
                ex.require(
                    link.stage == "watch" and link.watch and link.watch.watch_id == obs.watch_id
                )
                pixels = link.inbox.consume(obs)
            return obs, pixels
        specs: dict[str, type[c.Connected]] = {
            "pulse": c.Pulse,
            "ready": c.Ready,
            "inspected": c.Inspected,
            "receipt": c.Receipt,
            "status": c.Report,
        }
        spec = specs.get(kind) if isinstance(kind, str) else None
        if spec is None:
            raise ex.Stale
        return spec.model_validate(raw), None


async def serve(ws: WebSocket, link: computer_link.Link, *, wake: bool) -> None:
    # The receive loop stays live during inference, including takeover and stop.
    reader = asyncio.create_task(receive(ws, link))
    choice: asyncio.Task | None = None
    signal = asyncio.Event()
    waiter = None
    if wake:
        ws.app.state.computer_wake = signal
        waiter = asyncio.create_task(signal.wait())
    observation = None
    try:
        while True:
            tasks = [t for t in (reader, choice, waiter) if t is not None]
            done, _ = await asyncio.wait(tasks, return_when=asyncio.FIRST_COMPLETED)
            outgoing = None
            if reader in done:
                msg, pixels = reader.result()
                if isinstance(msg, bytes):
                    outgoing = await link.block(msg)
                elif isinstance(msg, c.Pulse):
                    outgoing = await link.pulse(msg)
                elif isinstance(msg, c.Observation):
                    if link.watch and msg.watch_id == link.watch.watch_id and choice is None:
                        observation = msg
                        choice = asyncio.create_task(link.on_observation(msg, pixels))
                    pixels = None
                elif isinstance(msg, c.Inspected):
                    outgoing = await link.inspected(msg)
                elif isinstance(msg, c.Ready):
                    outgoing = await link.ready(msg)
                elif isinstance(msg, c.Receipt):
                    outgoing = await link.receipt(msg)
                elif isinstance(msg, c.Report):
                    outgoing = await link.report(msg)
                reader = asyncio.create_task(receive(ws, link))
            if choice and not link.watch:
                choice.cancel()
                await asyncio.gather(choice, return_exceptions=True)
                choice = observation = None
            if choice and choice in done and observation is not None:
                outgoing = await link.chosen(observation, choice.result())
                choice = observation = None
            if outgoing:
                await ws.send_json(outgoing.model_dump(mode="json", exclude_none=True))
            if waiter and waiter in done:
                signal.clear()
                waiter = asyncio.create_task(signal.wait())
                await ws.send_json(c.Wake(type="wake", epoch=link.epoch).model_dump())
    finally:
        if getattr(ws.app.state, "computer_wake", None) is signal:
            ws.app.state.computer_wake = None
        active = [t for t in (reader, choice, waiter) if t is not None]
        for task in active:
            task.cancel()
        await asyncio.gather(*active, return_exceptions=True)


@router.websocket("/companion/computer")
async def computer_socket(ws: WebSocket) -> None:
    settings = ws.app.state.settings
    link = None
    try:
        supplied = credential(ws)
        async with session_scope() as db:
            device = await db.get(cu.Device, settings.actor_id)
            ex.require(
                device and device.token_hash and hmac.compare_digest(device.token_hash, supplied)
            )
        offered = ws.scope.get("subprotocols", ())
        frames = c.V2_FRAMES in offered
        v2 = frames or c.V2_PROTOCOL in offered
        await ws.accept(subprotocol=c.V2_FRAMES if frames else c.V2_PROTOCOL if v2 else None)
        async with asyncio.timeout(HEARTBEAT_TTL.total_seconds()):
            hello = c.Hello.model_validate(await read_json(ws))
            ex.require((hello.version == "computer.v2") == v2)
            ex.require(not hello.scope.guarded_copy or frames)
        async with session_scope() as db:
            device = await lock_device(db, settings.actor_id)
            ex.require(
                device and device.token_hash and hmac.compare_digest(device.token_hash, supplied)
            )
            welcome = await ex.open_link(db, device, hello)
        link = computer_link.Link(
            settings,
            ws.app.state.router,
            ws.app.state.secret_box,
            settings.actor_id,
            welcome.epoch,
            hello.max_image_bytes,
            inbox=computer_frames.Inbox(hello.max_image_bytes) if frames else None,
        )
        await ws.send_json(welcome.model_dump())
        await serve(ws, link, wake=hello.wake)
    except (
        WebSocketDisconnect,
        ValueError,
        TimeoutError,
        OSError,
        TypeError,
        KeyError,
        RecursionError,
    ):
        # Never include an untrusted frame, validation error, or URL in logs.
        with contextlib.suppress(WebSocketDisconnect, RuntimeError, OSError):
            await ws.close(1008)
    finally:
        if link:
            await link.close()
