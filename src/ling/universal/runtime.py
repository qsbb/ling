"""Live links belong to the API process. Other producers write durable calls."""

from __future__ import annotations

import asyncio
import contextlib
import json
import logging
import secrets
from datetime import timedelta

import httpx
from connectors.inbound_access import source_allowed
from sqlalchemy import select
from websockets.asyncio.client import connect

from ling.application.chat_input import WebInput, receive_input
from ling.contracts.errors import LingError
from ling.domains.conversation.service import ConversationService
from ling.infra.db import session_scope
from ling.infra.models import IdempotencyKey, Turn, User, Window, utcnow
from ling.infra.security import SecretBox
from ling.kernel.mcp_execution import digest
from ling.settings.service import ConfigService
from ling.universal import service as s
from ling.universal.protocol import MAX_FRAME, Catalog, Handshake, Input, Receipt

logger = logging.getLogger(__name__)


class Direct(connect):
    def process_redirect(self, exc: Exception) -> Exception:
        return exc


def decode(raw):
    s.require(len(raw.encode() if isinstance(raw, str) else raw) <= MAX_FRAME)
    data = json.loads(raw)
    s.require(isinstance(data, dict))
    return data


def check_access(ep, settings, conn, token=""):
    headers = conn.headers
    s.require(len(headers.getlist("authorization")) <= 1 and not conn.query_params)
    if ep.token:
        value = SecretBox(settings).decrypt(ep.token)
        supplied = headers.get("authorization", "Bearer " + token)
        s.require(
            secrets.compare_digest(supplied.encode(), ("Bearer " + value).encode()),
            "设备令牌不匹配",
        )
    s.require(
        source_allowed(
            conn.client.host if conn.client else None,
            headers,
            has_credential=bool(ep.token),
            allowed_ips=ep.ips,
        ),
        "不允许此连接来源",
    )


async def open_link(settings, key, hello, *, conn=None, transport=None, version=None):
    request = Handshake.model_validate(hello)
    async with session_scope() as db:
        ep = await s.endpoint(db, settings.actor_id, key)
        if conn is not None:
            s.require(ep.transport == transport)
            check_access(ep, settings, conn, request.token)
        else:
            s.require(ep.version == version and ep.transport == transport and not s.live(ep))
        lease = await s.handshake(db, ep, request.device)
        return {"type": "welcome", "version": "1", "lease": lease, "generation": ep.generation}


async def input_event(app, key, lease, event: Input):
    settings = app.state.settings
    async with session_scope() as db:
        cutoff = utcnow()
        ep = await s.endpoint(db, settings.actor_id, key, lock=event.type != "interrupt")
        s.connected(ep, lease)
        rule = await db.scalar(
            select(s.Rule).where(
                s.Rule.endpoint == key,
                s.Rule.capability == event.capability,
                s.Rule.policy == "allow",
            )
        )
        if not rule:
            raise s.Rejected("输入未授权")
        s.require((await s.bound(db, ep, rule))["kind"] == "input")
        win = await db.get(Window, rule.source)
        if not win:
            raise s.Rejected("会话不可用")
        s.require(win.channel == "web" and s.permit(settings, win.id))
        owner = await db.scalar(
            select(User).where(
                User.subject_id == win.subject_id, User.role == "owner", User.disabled.is_(False)
            )
        )
        if not owner or owner.must_change_password:
            raise s.Rejected("账号不可用")
        if event.type == "interrupt":
            # Lock *all* affected endpoints in the same order as presentation settlement.
            # The event marker and all cancellations commit together.
            keys = select(s.Rule.endpoint).where(s.Rule.source == win.id)
            peers = {
                peer.id: peer
                for peer in await db.scalars(
                    select(s.Endpoint)
                    .where(
                        s.Endpoint.id.in_(keys),
                        s.Endpoint.actor_id == settings.actor_id,
                        ~s.Endpoint.deleted,
                    )
                    .order_by(s.Endpoint.id)
                    .with_for_update()
                    .execution_options(populate_existing=True)
                )
            }
            s.require(key in peers)
            s.connected(peers[key], lease)
            fresh = await db.get(s.Rule, rule.id, populate_existing=True)
            if not fresh or fresh.source != win.id or fresh.policy != "allow":
                raise s.Rejected("输入未授权")
            await s.bound(db, peers[key], fresh)
            ack = {"type": "interrupt.accepted", "event_id": event.event_id}
            marker = digest(["universal.interrupt", key, event.capability, event.event_id])
            if await db.get(IdempotencyKey, marker):
                return ack
            db.add(
                IdempotencyKey(
                    id=marker, scope="universal.interrupt", key=marker, result_ref=win.id
                )
            )
            turns = await db.scalars(
                select(Turn.id).where(
                    Turn.window_id == win.id,
                    Turn.created_at <= cutoff,
                    Turn.state.in_(("pending", "streaming")),
                )
            )
            for tid in turns:
                if not event.turn_id or event.turn_id == tid:
                    stamp = s.stop_key(win.id, tid)
                    if not await db.get(IdempotencyKey, stamp):
                        db.add(
                            IdempotencyKey(
                                id=stamp, scope="universal.stopped", key=stamp, result_ref=tid
                            )
                        )
            for op in await db.scalars(
                select(s.Call).where(
                    s.Call.source == win.id,
                    s.Call.endpoint.in_(peers.keys()),
                    s.Call.created_at <= cutoff,
                    s.Call.state.in_((*s.PENDING, *s.SENT)),
                )
            ):
                if (not event.turn_id or op.turn_id == event.turn_id) and op.context["kind"] in (
                    "action",
                    "speech",
                    "display",
                ):
                    s.stop(op, peers[op.endpoint])
            return ack
        else:
            s.require(event.text.strip())
            scope = (rule.id, rule.version, rule.binding, key, lease)
            await db.commit()

            # The administrator explicitly bound this input device to this private window.
            # Recheck the lease and rule at the final transaction boundary after model wait.
            async def verify(session):
                rid, revision, binding, eid, ticket = scope
                fresh = await s.endpoint(session, settings.actor_id, eid)
                s.connected(fresh, ticket)
                latest = await session.get(s.Rule, rid, populate_existing=True)
                s.require(latest and latest.version == revision and latest.binding == binding)
                await s.bound(session, fresh, latest)

            accepted = await receive_input(
                app.state.chat_runtime(settings, app.state.router),
                window_id=win.id,
                source=WebInput(
                    win.subject_id,
                    owner.id,
                    "device:" + digest([key, event.event_id]),
                    event.text,
                    verify_device=verify,
                ),
                conversation=ConversationService(db, actor_id=settings.actor_id),
                config=ConfigService(
                    db, app.state.secret_box, test_mode_default=settings.test_mode
                ),
            )
            return {
                "type": "input.accepted",
                "event_id": event.event_id,
                "turn_id": accepted.turn_id,
            }


async def dispatch(app, key, lease, body, *, conn=None):
    settings = app.state.settings
    kind = body.get("type")
    async with session_scope() as db:
        ep = await s.endpoint(db, settings.actor_id, key)
        if conn is not None:
            s.require(ep.transport in ("poll", "http"))
            check_access(ep, settings, conn)
        s.connected(ep, lease)
        if ep.until < utcnow() + timedelta(seconds=30):
            ep.until = utcnow() + timedelta(seconds=s.LEASE)
        if kind == "claim":
            s.require(conn is None or ep.transport == "poll")
            if not ep.ready:
                return {"type": "catalog.list", "request_id": str(ep.generation)}
            return await s.claim(db, settings, ep) or {"type": "idle"}
        if kind == "catalog.changed":
            ep.ready = False
            return {"type": "catalog.list", "request_id": str(ep.generation)}
        if kind == "catalog.result":
            await s.publish(db, ep, Catalog.model_validate(body))
            return {"type": "catalog.accepted", "revision": ep.catalog["revision"]}
        if kind in ("result", "progress", "receipt"):
            return {
                "type": "recorded",
                **await s.receipt(db, settings, ep, Receipt.model_validate(body)),
            }
        if kind == "ping":
            return {"type": "pong"}
        s.require(kind in ("input.final", "interrupt"), "未知事件")
    try:
        return await input_event(app, key, lease, Input.model_validate(body))
    except (LingError, s.Rejected):
        return {"type": "input.rejected", "event_id": body.get("event_id")}


async def disconnect(settings, key, lease):
    async with session_scope() as db:
        ep = await db.get(s.Endpoint, key, with_for_update=True)
        if ep and ep.actor_id == settings.actor_id and ep.lease == digest(lease):
            await s.invalidate(db, ep)


async def socket_loop(app, key, recv, send, *, conn=None, version=None):
    settings = app.state.settings
    hello = decode(await asyncio.wait_for(recv(), 10))
    welcome = await open_link(
        settings,
        key,
        hello,
        conn=conn,
        transport="reverse_ws" if conn else "forward_ws",
        version=version,
    )
    lease = welcome["lease"]
    reader = None
    try:
        await send(json.dumps(welcome))
        reader = asyncio.create_task(recv())
        next_refresh = 0.0
        while True:
            packet = await dispatch(app, key, lease, {"type": "claim"})
            now = asyncio.get_running_loop().time()
            if packet["type"] == "catalog.list":
                if now >= next_refresh:
                    await send(json.dumps(packet))
                    next_refresh = now + 5
            elif packet["type"] != "idle":
                await send(json.dumps(packet, ensure_ascii=False))
            done, _ = await asyncio.wait([reader], timeout=0.12)
            if done:
                body = decode(reader.result())
                reader = asyncio.create_task(recv())
                s.require(body.get("type") != "claim")
                reply = await dispatch(app, key, lease, body)
                if reply["type"] != "recorded":
                    await send(json.dumps(reply))
    finally:
        if reader:
            reader.cancel()
            await asyncio.gather(reader, return_exceptions=True)
        await disconnect(settings, key, lease)


async def exchange(client, url, body):
    async with client.stream("POST", url, json=body) as response:
        response.raise_for_status()
        raw = bytearray()
        async for chunk in response.aiter_bytes():
            s.require(len(raw) + len(chunk) <= MAX_FRAME)
            raw.extend(chunk)
        return decode(raw)


async def outbound(app, ep):
    settings = app.state.settings
    headers = (
        {"Authorization": "Bearer " + SecretBox(settings).decrypt(ep.token)} if ep.token else {}
    )
    if ep.transport == "forward_ws":
        async with Direct(
            ep.url, additional_headers=headers, proxy=None, max_size=MAX_FRAME, open_timeout=8
        ) as ws:
            await socket_loop(app, ep.id, ws.recv, ws.send, version=ep.version)
        return
    async with httpx.AsyncClient(headers=headers, timeout=8, trust_env=False) as client:
        hello = await exchange(client, ep.url, {"type": "hello", "version": "1"})
        welcome = await open_link(settings, ep.id, hello, transport="http", version=ep.version)
        lease = welcome["lease"]
        try:
            # Also permits an asynchronous device to report progress by POST.
            client.headers["X-Ling-Link"] = lease
            next_refresh = 0.0
            while True:
                packet = await dispatch(app, ep.id, lease, {"type": "claim"})
                now = asyncio.get_running_loop().time()
                if packet["type"] == "idle" and now >= next_refresh:
                    packet = {"type": "catalog.list", "request_id": str(welcome["generation"])}
                if packet["type"] != "idle":
                    packet["generation"] = welcome["generation"]
                    answer = await exchange(client, ep.url, packet)
                    if packet["type"] == "catalog.list":
                        s.require(answer.get("type") == "catalog.result")
                        next_refresh = now + 20
                    else:
                        s.require(
                            answer.get("operation_id") == packet["operation_id"]
                            and answer.get("type") in ("receipt", "progress", "result")
                        )
                    await dispatch(app, ep.id, lease, answer)
                await asyncio.sleep(0.25)
        finally:
            await disconnect(settings, ep.id, lease)


async def supervise(app):
    tasks: dict[str, asyncio.Task] = {}
    versions = {}

    async def run(peer):
        delay = 1
        while True:
            try:
                async with session_scope() as db:
                    current = await s.endpoint(db, app.state.settings.actor_id, peer.id, lock=False)
                    s.require(current.version == peer.version and not s.live(current))
                await outbound(app, peer)
            except Exception as exc:
                logger.info("通用设备连接暂不可用 id=%s type=%s", peer.id, type(exc).__name__)
            await asyncio.sleep(delay)
            delay = min(delay * 2, 30)

    try:
        while True:
            async with session_scope() as db:
                rows = (
                    await db.scalars(
                        select(s.Endpoint).where(
                            s.Endpoint.actor_id == app.state.settings.actor_id,
                            s.Endpoint.enabled,
                            s.Endpoint.transport.in_(["http", "forward_ws"]),
                        )
                    )
                ).all()
            enabled = {ep.id: ep.version for ep in rows}
            for key in list(tasks):
                if enabled.get(key) != versions[key]:
                    task = tasks.pop(key)
                    task.cancel()
                    await asyncio.gather(task, return_exceptions=True)
            for ep in rows:
                if ep.id not in tasks:
                    tasks[ep.id] = asyncio.create_task(run(ep))
                    versions[ep.id] = ep.version
            await asyncio.sleep(1)
    finally:
        for task in tasks.values():
            task.cancel()
        await asyncio.gather(*tasks.values(), return_exceptions=True)


@contextlib.asynccontextmanager
async def links(app):
    task = asyncio.create_task(supervise(app), name="universal-links")
    try:
        yield
    finally:
        task.cancel()
        await asyncio.gather(task, return_exceptions=True)
