"""Shared OneBot socket and owner-only transport diagnostics."""

from __future__ import annotations

import asyncio
import contextlib
import secrets
import time
from collections.abc import AsyncIterator
from dataclasses import dataclass
from types import SimpleNamespace
from typing import Literal

from fastapi import APIRouter, Request, WebSocket, WebSocketDisconnect
from pydantic import BaseModel, ConfigDict, Field
from websockets.protocol import State

from ling.api.deps import DbSession
from ling.api.errors import LingError
from ling.api.guards import OwnerAuth, OwnerWrite
from ling.contracts.v1 import ErrorCode
from ling.infra.models import ConnectorInstance, OneBotRecoveryReceiver
from ling.settings.connector_overrides import (
    active_generation,
    onebot_active_values,
    resolve_field_values,
)

router = APIRouter()


class _Peer:
    """Adapt ASGI to the same handshake, generation and observation path as a TCP listener."""

    def __init__(self, ws: WebSocket) -> None:
        self.ws = ws
        self.remote_address = ws.client
        self.request = SimpleNamespace(path=ws.url.path, headers=ws.headers)
        self.state = State.OPEN

    async def send(self, raw: str) -> None:
        await self.ws.send_text(raw)

    async def close(self, code: int, reason: str) -> None:
        if self.state is State.OPEN:
            self.state = State.CLOSED
            with contextlib.suppress(WebSocketDisconnect, RuntimeError, OSError):
                await self.ws.close(code, reason)

    async def __aiter__(self) -> AsyncIterator[str | bytes]:
        while self.state is State.OPEN:
            data = await self.ws.receive()
            if data["type"] == "websocket.disconnect":
                self.state = State.CLOSED
                break
            yield data["text"] if data.get("text") is not None else data["bytes"]


@router.websocket("/instances/{instance_id}/ws")
async def shared_socket(ws: WebSocket, instance_id: str) -> None:
    runtime = getattr(ws.app.state, "connector_runtime", None)
    server = runtime.components("onebot", instance_id).get("onebot_ws_server") if runtime else None
    peer = _Peer(ws)
    if (not server or not server.shared or server.transport.stopped or ws.query_params
            or any(len(ws.headers.getlist(k)) > 1 for k in ("authorization", "x-self-id", "x-client-role"))
            or not server._authorized("", ws.headers, peer=ws.client.host if ws.client else None)):
        await peer.close(1008, "unavailable")
        return
    await ws.accept()
    try:
        await server._handler(peer)
    finally:
        await peer.close(1000, "closed")


@dataclass(frozen=True)
class _Check:
    expires: float
    owner: str
    instance: str
    generation: int
    mode: str
    listener: str
    account: str
    connection: str


class TransportCheck(BaseModel):
    model_config = ConfigDict(extra="forbid")
    target_mode: Literal["reverse_ws", "forward_ws"]
    listener: Literal["dedicated", "shared"] = "shared"
    expected_generation: int = Field(ge=0, strict=True)


def _checks(request: Request) -> dict[str, _Check]:
    state = request.app.state
    if not hasattr(state, "onebot_checks"):
        state.onebot_checks = {}
    checks = state.onebot_checks
    for key, proof in list(checks.items()):
        if proof.expires <= time.monotonic():
            checks.pop(key)
    return checks


def consume_transport_check(request: Request, instance_id: str, check_id: str, generation: int,
                            actor_id: str, current: dict, effective: dict) -> bool:
    """Called once under the instance configuration lock. Never accept a changed endpoint."""
    from ling.kernel.onebot_ipc import worker_status

    proof = _checks(request).pop(check_id, None)
    if not proof or (proof.owner, proof.instance, proof.generation) != (actor_id, instance_id, generation):
        return False
    runtime = request.app.state.connector_runtime
    connector = runtime.connector("onebot", instance_id)
    transport = getattr(connector, "ws_transport", None)
    if (not transport or not transport.ready or proof.connection != transport.connection_id
            or proof.account != connector.configured_account_id or connector.login_account_mismatch
            or worker_status(request.app, instance_id) != "ready"):
        return False
    expected = {**current, "LING_ONEBOT_TRANSPORT": proof.mode, "LING_ONEBOT_WS_LISTENER": proof.listener}
    return (onebot_active_values(current) == onebot_active_values(runtime.snapshot("onebot", instance_id))
            and onebot_active_values(effective) == onebot_active_values(expected)
            and all(effective.get(k) == current.get(k) for k in set(effective) | set(current)
                    if k not in {"LING_ONEBOT_TRANSPORT", "LING_ONEBOT_WS_LISTENER"}))


@router.get("/instances/{instance_id}/transport")
async def transport_status(request: Request, instance_id: str, auth: OwnerAuth, session: DbSession) -> dict:
    from ling.kernel.onebot_ipc import worker_status

    runtime = request.app.state.connector_runtime
    connector = runtime.connector("onebot", instance_id)
    directory = await session.get(ConnectorInstance, ("onebot", instance_id))
    if ((not directory and instance_id != "default" and not connector)
            or directory and directory.deleted_at):
        raise LingError(ErrorCode.not_found, "找不到此实例", status_code=404)
    saved = await resolve_field_values(
        session, scope="onebot", instance_id=instance_id, settings=request.app.state.settings
    )
    mode = saved.text("LING_ONEBOT_TRANSPORT") or "legacy"
    enabled = directory is None or directory.enabled
    transport = getattr(connector, "ws_transport", None) if enabled else None
    result = {
        "instance_id": instance_id, "mode": mode, "http_received": getattr(connector, "http_received", 0),
        "listener": ("dedicated" if mode == "legacy" and transport and transport.reverse
                     else saved.text("LING_ONEBOT_WS_LISTENER") or "shared"),
        "generation": saved.generation,
        "phase": "disabled" if not enabled else "listening" if connector else "blocked", "identity": "unverified",
        "account_id": None, "reason": None, "worker": worker_status(request.app, instance_id),
        "actions": {"read_probe": "unknown", "last_confirmed_send_at": None},
        "inbound": {"last_private_at": None, "last_group_at": None},
    }
    if transport:
        result.update(transport.status())
    return result


@router.post("/instances/{instance_id}/transport/check")
async def check_transport(request: Request, instance_id: str, body: TransportCheck,
                          auth: OwnerWrite, session: DbSession) -> dict:
    from connectors.onebot.ws_session import login_id

    from ling.kernel.onebot_ipc import REPORT_TTL, check_worker
    from ling.kernel.onebot_recovery import _account_digest
    from ling.ports.channel import ChannelError

    runtime = request.app.state.connector_runtime
    connector = runtime.connector("onebot", instance_id)
    generation = await active_generation(session, "onebot", instance_id)
    if generation != body.expected_generation:
        raise LingError(ErrorCode.conflict, "配置已变化，请刷新后再检查", status_code=409)

    from ling.ops import diagnostics as diag

    stage = "configuration"

    def failure(reason: str, code: str = "invalid_configuration") -> dict:
        diag.record("platform", "transport", "failed", stage=stage, code=code,
                    instance_id=instance_id, owner_only=True)
        return {"ok": False, "reason": reason, "account_id": None, "generation": generation,
                "transport_check_id": None, "instance_id": instance_id}

    transport = getattr(connector, "ws_transport", None)
    if not transport or not transport.ready or not transport.legacy:
        return failure("请先确认原来的 WebSocket 已连入，且只有一个客户端")
    values = runtime.snapshot("onebot", instance_id)
    reverse = body.target_mode == "reverse_ws"
    if (reverse != transport.reverse or (reverse and body.listener != "dedicated")
            or bool(values.get("LING_ONEBOT_WS_PORT")) == bool(values.get("LING_ONEBOT_WS_URL"))):
        return failure("请先只保留一个事件来源，沿用原来的 WebSocket 地址检查")
    account = connector.configured_account_id
    if not account:
        return failure("请先在原配置中填写并核对机器人 QQ 号")
    binding = await session.get(OneBotRecoveryReceiver, (request.app.state.settings.actor_id, instance_id))
    owner = str(auth.user.subject_id)
    if binding and (binding.owner_subject_id != owner or binding.account_digest != _account_digest(account)
                    or not reverse or not values.get("LING_ONEBOT_WS_TOKEN")):
        return failure("已绑定的接收账号或受管群接收条件与目标配置不符")
    connection = transport.connection_id
    # Release the database connection before waiting for the peer and worker.
    await session.commit()
    try:
        async with asyncio.timeout(connector._config.timeout_seconds):
            stage = "ws_login"
            with diag.scope(owner_only=True, instance_id=instance_id):
                identity = await transport.call("get_login_info", {}, timeout=connector._config.timeout_seconds)
            if login_id(identity) != account:
                return failure("HTTP、WebSocket 和配置中的登录账号未能核对一致", "account_mismatch")
            stage = "http_login"
            if login_id(await connector._call_http("get_login_info", {})) != account:
                return failure("HTTP、WebSocket 和配置中的登录账号未能核对一致", "account_mismatch")
    except (ChannelError, TimeoutError) as exc:
        return failure("未能通过原连接核对账号，请检查 HTTP 服务和双向 WebSocket 回执",
                       "timeout" if isinstance(exc, TimeoutError) else "login_unconfirmed")
    stage = "worker"
    if not await check_worker(request.app, instance_id):
        return failure("后台服务尚未通过同一条连接完成只读检查", "worker_unavailable")
    stage = "recheck"
    if (not connection or transport.connection_id != connection or not transport.ready
            or runtime.connector("onebot", instance_id) is not connector):
        return failure("检查期间连接发生了变化，请重新检查", "connection_changed")
    checks = _checks(request)
    if len(checks) >= 128:
        checks.pop(next(iter(checks)))
    key = secrets.token_urlsafe(32)
    checks[key] = _Check(time.monotonic() + REPORT_TTL, owner, instance_id, generation,
                         body.target_mode, body.listener, account, connection)
    diag.record("platform", "transport", "succeeded", stage=stage, instance_id=instance_id, owner_only=True)
    return {"ok": True, "account_id": account, "reason": None, "generation": generation,
            "instance_id": instance_id, "transport_check_id": key, "expires_in": REPORT_TTL}
