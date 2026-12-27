"""OneBot 反向 WebSocket 的**服务端**（NapCat 作为客户端连过来）。

## 为什么要有这一种模式

ling 先做的是「客户端」模式（ling 连 NapCat 的 wsServer）。实测在这个环境里
**收不到消息事件**——只收到心跳：

    OneBot WS 已连接（headers=['X-Client-Role','X-Self-ID']）
    忽略 OneBot 事件: 暂不处理 OneBot 事件类型: meta_event   ← 只有这个

用完全相同的连接参数（含 `X-Client-Role: Universal`）单独探针验证过：
握手成功、心跳正常、但群消息事件一条都不推。换连接参数、重启 NapCat、
清掉残留连接都试过，现象不变。

反方向（插件当服务端、NapCat 当客户端连过来）则工作正常：

    # NapCat 侧配置示意
    "httpClients": []            # 不用 HTTP 上报
    # 反向 WS 客户端指向 ling 的 ws://<ling-host>:6799

也就是「ling 当服务端，NapCat 当客户端连过来」。这个方向是实现中**验证过**
的方向，所以默认走它。

## 与客户端模式的关系

两种模式共用同一套受理（`ling.kernel.inbound_intake`），协议差异只在这层：
谁发起连接、谁验 token。

客户端模式保留（`LING_ONEBOT_WS_URL`），但**默认不用**——原因如上，
不是设计偏好，是实测不通。
"""

from __future__ import annotations

import asyncio
import contextlib
import json
import logging
import secrets
from dataclasses import asdict, dataclass, field, replace
from datetime import UTC, datetime
from typing import Any

from connectors.inbound_access import source_allowed

from ling.kernel.group_arrivals import receive_in_order
from ling.kernel.onebot_group_pilot import Pilot
from ling.ports.channel import ChannelConnector

from .ws_session import MAX_FRAME, Session, WsTransport

logger = logging.getLogger("ling.connectors.onebot.ws_server")

# A single observer per reverse listener, not one SQL poll per frame or socket.
_GENERATION_CHECK_INTERVAL = 3.0
_GENERATION_LOOKUP_TIMEOUT = 2.0
_GENERATION_CLOSE_REASON = "onebot receiver generation changed"
_RECOVERY_REASONS = frozenset({
    "access_denied", "invalid_event", "message_id_invalid", "message_too_large",
    "receiver_mismatch", "receiver_not_bound", "receiver_unverified", "recall_invalid",
    "before_intake", "source_invalid", "storage_unavailable", "transport_unverified", "bound_group_intake_paused",
})


@dataclass(frozen=True)
class _GenerationLookup:
    proved: bool
    epoch: int | None = None


@dataclass
class _InboundObservation:
    received: int = 0
    last_heartbeat_at: str | None = None
    last_heartbeat_reported_online: bool | None = None
    last_message_frame_at: str | None = None
    last_private_frame_at: str | None = None
    last_group_frame_at: str | None = None
    last_recovery_accepted_at: str | None = None
    last_recovery_rejection_at: str | None = None
    last_recovery_reason: str | None = None
    processing_frames: int = 0
    last_processing_completed_at: str | None = None

    @classmethod
    def combine(cls, peers: list[_InboundObservation]) -> _InboundObservation:
        if not peers:
            return cls()
        heartbeat = max(peers, key=lambda p: p.last_heartbeat_at or "")
        rejection = max(peers, key=lambda p: p.last_recovery_rejection_at or "")
        return cls(
            received=sum(p.received for p in peers),
            last_heartbeat_at=heartbeat.last_heartbeat_at,
            last_heartbeat_reported_online=heartbeat.last_heartbeat_reported_online,
            last_message_frame_at=max(p.last_message_frame_at or "" for p in peers) or None,
            last_private_frame_at=max(p.last_private_frame_at or "" for p in peers) or None,
            last_group_frame_at=max(p.last_group_frame_at or "" for p in peers) or None,
            last_recovery_accepted_at=max(p.last_recovery_accepted_at or "" for p in peers) or None,
            last_recovery_rejection_at=rejection.last_recovery_rejection_at,
            last_recovery_reason=rejection.last_recovery_reason,
            processing_frames=sum(p.processing_frames for p in peers),
            last_processing_completed_at=max(p.last_processing_completed_at or "" for p in peers) or None,
        )


@dataclass
class _RecoveryPeer:
    scope: tuple[str, str]
    generation: _GenerationLookup
    account_digest: str
    observation: _InboundObservation = field(default_factory=_InboundObservation)
    connected_at: datetime = field(default_factory=lambda: datetime.now(UTC))


class OneBotWsServer:
    """监听一个 WS 端口，把 NapCat 推来的事件交给统一受理入口。"""

    def __init__(
        self,
        *,
        host: str,
        port: int,
        app: object,
        connector: ChannelConnector,
        token: str | None = None,
        shared: bool = False,
        source_ips: str = "",
        trusted_instance_key: tuple[str, str] | None = None,
    ) -> None:
        self.shared = shared
        self.transport = WsTransport(connector, reverse=True)
        self.host = host
        self.port = port
        self.token = token
        self.source_ips = source_ips
        self._app = app
        self._connector = connector
        self._trusted_instance_key = trusted_instance_key
        self.clients = 0
        self.received = 0
        self.last_error: str | None = None
        self._server: Any = None
        self._generation_watch: asyncio.Task[None] | None = None
        self._generation_sockets: dict[Any, _RecoveryPeer] = {}
        self._pilot_socket: Any = None
        self._active_pilot: Pilot | None = None
        self._pilot_handshake = 0
        self._generation_lookup_failed = False
        self._generation_reconnects = 0
        self._listener_history = _InboundObservation()

    # ------------------------------------------------------------ 鉴权

    def _authorized(self, path: str, headers: Any, *, peer: str | None = None) -> bool:
        if not source_allowed(peer, headers, has_credential=bool(self.token),
                              allowed_ips=self.source_ips):
            return False
        if not self.token:
            return True
        auth = ""
        try:
            auth = str(headers.get("Authorization") or "")
        except Exception:  # noqa: BLE001 - 头拿不到就当没有
            auth = ""
        if auth.lower().startswith("bearer ") and secrets.compare_digest(auth[7:].strip().encode(), self.token.encode()):
            return True
        if not self.shared and "access_token=" in (path or ""):
            from urllib.parse import parse_qs, urlparse

            query = parse_qs(urlparse(path).query)
            if secrets.compare_digest((query.get("access_token") or [""])[0].encode(), self.token.encode()):
                return True
        return False

    # ------------------------------------------------------------ 单条消息

    async def handle_raw(self, raw: str | bytes, *, recovery_transport_verified: bool = False,
                         recovery_connection_epoch: int | None = None,
                         qq_event_verified: bool = False,
                         session: Session | None = None,
                         _pilot: Pilot | None = None,
                         _observation: _InboundObservation | None = None) -> dict | None:
        """解析一条原始帧并处理。坏帧只丢一条，不断连接。"""
        try:
            payload = json.loads(raw.decode("utf-8") if isinstance(raw, bytes) else raw)
        except (ValueError, UnicodeDecodeError) as exc:
            logger.warning("WS 帧不是合法 JSON，已丢弃: %s", type(exc).__name__)
            return None
        if not isinstance(payload, dict):
            logger.warning("WS 帧不是对象，已丢弃")
            return None

        from ling.kernel.inbound_intake import process_inbound_payload
        from ling.kernel.onebot_notices import notice_kind

        self.received += 1
        post_type = payload.get("post_type")
        now = datetime.now(UTC).isoformat()
        observations = [self._listener_history]
        matches = getattr(self._connector, "recovery_header_matches", None)
        presented_account = payload.get("self_id")
        if (_observation is not None and type(presented_account) in (int, str)
                and callable(matches) and matches(str(presented_account))):
            # Don't label another account's JSON as fresh for this socket. This is
            # diagnostics only: the actual intake independently re-verifies authority.
            observations.append(_observation)
        for observed in observations:
            observed.received += 1
            if post_type == "meta_event" and payload.get("meta_event_type") == "heartbeat":
                observed.last_heartbeat_at = now
                reported_status = payload.get("status")
                online = reported_status.get("online") if isinstance(reported_status, dict) else None
                observed.last_heartbeat_reported_online = online if isinstance(online, bool) else None
            if post_type == "message":
                observed.last_message_frame_at = now
                if payload.get('message_type') == 'group':
                    observed.last_group_frame_at = now
                elif payload.get('message_type') == 'private':
                    observed.last_private_frame_at = now
            observed.processing_frames += 1
        from ling.ops import diagnostics as diag

        connection = self.transport.connection_id
        with diag.scope(
            fresh=True, instance_id=self._trusted_instance_key[1] if self._trusted_instance_key else None,
            connection_id=diag.digest_ref(connection) if connection else None,
        ):
            try:
                if notice_kind(payload):
                    # A universal socket has already matched get_login_info on this
                    # connection. Legacy reverse sockets use token + X-Self-ID.
                    verified = bool(
                        session and self.transport.current is session and self.transport.ready
                        and (session.verified or self.transport.legacy and qq_event_verified)
                    )
                else:
                    verified = recovery_transport_verified or (qq_event_verified and (
                        post_type == "request"
                        or post_type == "notice" and payload.get("notice_type") == "group_increase"
                    ))
                result = await process_inbound_payload(
                    self._app,
                    self._connector,
                    payload,
                    trusted_instance_key=self._trusted_instance_key,
                    recovery_transport_verified=verified,
                    recovery_connection_epoch=recovery_connection_epoch,
                    group_pilot=replace(_pilot, group=str(payload.get("group_id", ""))) if _pilot is not None else None,
                )
            except Exception as exc:  # noqa: BLE001 - 单条失败不能断连接
                # Some nested exceptions contain platform payloads or secrets.
                logger.warning("WS 入站处理失败（连接保持）: %s", type(exc).__name__)
                diag.record("platform", "inbound", "failed", stage="dispatch", code="inbound_processing_failed")
                self.last_error = f"intake_failed:{type(exc).__name__}"
                return {"accepted": False, "reason": "处理失败"}
            finally:
                completed = datetime.now(UTC).isoformat()
                for observed in observations:
                    observed.processing_frames -= 1
                    observed.last_processing_completed_at = completed

        if result.get("recovery") or result.get("group_ingress") == "ordinary":
            for observed in observations:
                if result.get("accepted"):
                    observed.last_recovery_accepted_at = completed
                else:
                    observed.last_recovery_rejection_at = completed
                    reason = result.get("reason")
                    observed.last_recovery_reason = (
                        reason if isinstance(reason, str) and reason in _RECOVERY_REASONS
                        else "not_admitted"
                    )

        # **成功路径也要留一行**。
        #
        # 这一行不是可有可无：之前"入站到底通没通"排查了很久，原因就是
        # 消息处理成功时**什么日志都没有**——我一直在 grep 一个不存在的行，
        # 于是把"已经通了"误判成"帧根本没到"。心跳（meta_event）刷屏的时候
        # 尤其容易看不出来。
        if post_type == "message" and not result.get("recovery"):
            logger.info("WS 入站消息受理结果：%s", result.get("accepted") is True)
        return result

    # ------------------------------------------------------------ 连接处理

    @property
    def verified_since(self) -> str | None:
        peer = self._generation_sockets.get(self._pilot_socket)
        if peer is not None and self._active_pilot is not None and self._active_pilot.current():
            return peer.connected_at.isoformat()
        return None

    async def _publish_connection(self, instance: str) -> None:
        from ling.kernel.onebot_intake import connection_changed

        try:
            await connection_changed(self._app, instance, self)
        except Exception as exc:
            logger.warning("群连接状态同步失败 type=%s", type(exc).__name__)

    def intake_changed(self) -> None:
        """Only invalidate group capabilities. Private traffic keeps its socket."""
        self._pilot_handshake += 1
        self._active_pilot = self._pilot_socket = None
        self._generation_sockets.clear()
        if self._server is not None and self._generation_watch is None and self._recovery_scope():
            self._generation_watch = asyncio.create_task(
                self._watch_recovery_generation(), name="onebot-reverse-generation",
            )

    def _recovery_scope(self) -> tuple[str, str] | None:
        from ling.kernel.onebot_intake import enabled_instances

        settings = getattr(getattr(self._app, "state", None), "settings", None)
        trusted = self._trusted_instance_key
        if (self.token and trusted and trusted[0] == "onebot" and settings is not None
                and trusted[1] in enabled_instances(self._app)):
            return settings.actor_id, trusted[1]
        return None

    async def _current_generation(self, scope: tuple[str, str]) -> _GenerationLookup:
        from ling.kernel.onebot_recovery import capture_receiver_epoch

        try:
            async with asyncio.timeout(_GENERATION_LOOKUP_TIMEOUT):
                epoch = await capture_receiver_epoch(*scope)
        except Exception as exc:  # noqa: BLE001 - no epoch proof means no reconnect decision
            if not self._generation_lookup_failed:
                logger.warning("OneBot recovery WS generation unavailable type=%s", type(exc).__name__)
            self._generation_lookup_failed = True
            return _GenerationLookup(proved=False)
        self._generation_lookup_failed = False
        return _GenerationLookup(proved=True, epoch=epoch)

    async def _watch_recovery_generation(self) -> None:
        while True:
            await asyncio.sleep(_GENERATION_CHECK_INTERVAL)
            scope = self._recovery_scope()
            # Freeze this set before awaiting SQL, so a connection registered after
            # the snapshot cannot be closed using old observation state.
            candidates = tuple(self._generation_sockets.items())
            if scope is None or not candidates:
                continue
            current = await self._current_generation(scope)
            if not current.proved or current.epoch is None:
                # Before initial binding or during a DB failure, keep the original
                # intake fence, and don't induce an unbounded reconnect storm.
                continue
            outdated = [socket for socket, peer in candidates
                        if peer.scope == scope and peer.generation.proved
                        and peer.generation.epoch != current.epoch
                        and socket in self._generation_sockets]
            for socket in outdated:
                self._generation_sockets.pop(socket, None)
                self._generation_reconnects += 1
                logger.info("OneBot recovery WS reconnect requested: receiver_generation_changed")
            if outdated:
                await asyncio.gather(
                    *(socket.close(code=1012, reason=_GENERATION_CLOSE_REASON) for socket in outdated),
                    return_exceptions=True,
                )

    async def _live_receiver_matches(self, account: str) -> bool:
        verify = getattr(self._connector, "verified_recovery_receiver", None)
        return bool(callable(verify) and await verify(refresh=True) == account)

    async def _handler(self, ws: Any) -> None:
        path = getattr(getattr(ws, "request", None), "path", "") or ""
        headers = getattr(getattr(ws, "request", None), "headers", {}) or {}
        remote = ws.remote_address
        peer = remote[0] if isinstance(remote, tuple) and remote else None
        if not self._authorized(path, headers, peer=peer):
            logger.warning("OneBot 反向 WS 连接被拒绝：请检查来源 IP 或 Token")
            await ws.close(code=1008, reason="unauthorized")
            return

        matches = getattr(self._connector, "recovery_header_matches", None)
        try:
            headers_ci = {str(k).lower(): v for k, v in headers.items()}
        except (KeyError, ValueError):
            await ws.close(code=1008, reason="invalid headers")
            return
        asserted_id = headers_ci.get("x-self-id")
        async with self.transport.connect(
            ws, asserted=asserted_id, role=headers_ci.get("x-client-role", "")
        ) as events:
            if events is not None:
                await self._ingest(ws, events, asserted_id, matches)

    async def _ingest(self, ws: Any, events: Any, asserted_id: str | None, matches: Any) -> None:
        recovery_verified = bool(self.token and asserted_id and callable(matches) and matches(asserted_id))
        recovery_peer = None
        scope = self._recovery_scope() if recovery_verified else None
        if scope is not None and asserted_id is not None:
            from ling.kernel.onebot_recovery import _account_digest

            generation = await self._current_generation(scope)
            # The epoch stays immutable. Reconnect on a verified change rather than
            # silently promoting an earlier socket to another receiver generation.
            recovery_peer = _RecoveryPeer(scope, generation, _account_digest(asserted_id))
            self._generation_sockets[ws] = recovery_peer
        recovery_epoch = recovery_peer.generation.epoch if recovery_peer else None
        self.clients += 1
        logger.info("NapCat 已连入 OneBot WS 服务端（当前 %d 个连接）", self.clients)
        try:
            pilot = None
            if scope and recovery_epoch is not None and asserted_id is not None:
                from websockets.protocol import State

                if scope == self._recovery_scope():
                    self._pilot_handshake += 1
                    handshake = self._pilot_handshake
                    # Do this once per socket, never on every pilot message.
                    if (await self._live_receiver_matches(asserted_id)
                            and handshake == self._pilot_handshake and ws.state is State.OPEN):
                        self._pilot_socket = ws
                        revision = getattr(self._connector, "_pilot_identity_revision", 0)
                        pilot = Pilot(
                            self._app, self._connector, scope[1], asserted_id,
                            "", recovery_epoch,
                            lambda: self._pilot_socket is ws and ws.state is State.OPEN
                            and self._generation_sockets.get(ws) is recovery_peer
                            and getattr(self._connector, "_pilot_identity_revision", 0) == revision,
                        )
                        self._active_pilot = pilot
                        await self._publish_connection(scope[1])
                        logger.info("OneBot 当前连接已核对接收账号")

            async def dispatch(raw: str | bytes) -> None:
                await self.handle_raw(
                    raw, recovery_transport_verified=(recovery_verified and recovery_epoch is not None
                        and self._generation_sockets.get(ws) is recovery_peer),
                    qq_event_verified=recovery_verified,
                    session=events,
                    recovery_connection_epoch=recovery_epoch,
                    _pilot=pilot,
                    _observation=(recovery_peer.observation
                                  if recovery_epoch is not None and recovery_peer else None),
                )

            await receive_in_order(events, dispatch)
        except asyncio.CancelledError:
            raise
        except Exception as exc:  # noqa: BLE001 - 单个连接出错不影响其它
            self.last_error = f"connection_closed:{type(exc).__name__}"
            logger.warning("OneBot WS 连接异常结束：%s", self.last_error)
        finally:
            if self._pilot_socket is ws:
                self._pilot_socket = None
                self._active_pilot = None
                if scope is not None:
                    await self._publish_connection(scope[1])
            self._generation_sockets.pop(ws, None)
            self.clients = max(0, self.clients - 1)
            logger.info("NapCat 断开 OneBot WS 服务端（剩余 %d 个连接）", self.clients)

    # ------------------------------------------------------------ 启停

    async def start(self) -> None:
        """启动监听；入站来源和可选 Token 在连接时校验。"""
        import websockets

        if not self.shared:
            self._server = await websockets.serve(self._handler, self.host, self.port, max_size=MAX_FRAME)
        notify = getattr(self._connector, "on_identity_invalidated", None)
        if callable(notify) and self._trusted_instance_key:
            instance = self._trusted_instance_key[1]
            notify(lambda: self._publish_connection(instance))
        if self._recovery_scope() is not None:
            self._generation_watch = asyncio.create_task(
                self._watch_recovery_generation(), name="onebot-reverse-generation",
            )
        logger.info("OneBot WS 已启用%s监听", "共享" if self.shared else "独立")

    async def stop(self) -> None:
        await self.transport.stop()
        if self._generation_watch is not None:
            self._generation_watch.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await self._generation_watch
            self._generation_watch = None
        if self._server is not None:
            self._server.close()
            with contextlib.suppress(Exception):
                await self._server.wait_closed()
            self._server = None
        notify = getattr(self._connector, "on_identity_invalidated", None)
        if callable(notify):
            notify(None)
            logger.info("OneBot WS 服务端已停止")

    def status(self) -> dict:
        return {
            "host": self.host,
            "port": self.port,
            "clients": self.clients,
            "received": self.received,
            "token_configured": bool(self.token),
            "last_error": self.last_error,
            "listener_history": asdict(self._listener_history),
            "generation_lookup_failed": self._generation_lookup_failed,
            "generation_reconnects": self._generation_reconnects,
        }

    def recovery_status(self, *, scope: tuple[str, str], epoch: int | None,
                        account_digest: str | None) -> dict:
        """Diagnostic evidence only for open sockets of the queried owner binding."""
        from websockets.protocol import State

        scope_active = (self._recovery_scope() == scope
                        and getattr(self._connector, "_ling_runtime_active", True) is not False)
        peers = [peer for socket, peer in self._generation_sockets.items()
                 if scope_active and peer.scope == scope and socket.state == State.OPEN]
        current = [peer.observation for peer in peers if epoch is not None and account_digest is not None
                   and peer.generation == _GenerationLookup(proved=True, epoch=epoch)
                   and peer.account_digest == account_digest]
        pilot = self._active_pilot
        peer = self._generation_sockets.get(self._pilot_socket)
        verified = (pilot is not None and peer is not None
                    and any(obs is peer.observation for obs in current) and pilot.current())
        return {
            "clients": self.clients,
            "normal_group_verified": verified,
            "connected_at": max((p.connected_at.isoformat() for p in peers
                                 if any(p.observation is obs for obs in current)), default=None),
            "current_binding": {"clients": len(current), **asdict(_InboundObservation.combine(current))},
            "listener_history": asdict(self._listener_history),
            "unproven_clients": sum(not peer.generation.proved for peer in peers),
            "generation_lookup_failed": self._generation_lookup_failed,
            "generation_reconnects": self._generation_reconnects,
        }


__all__ = ["OneBotWsServer"]
