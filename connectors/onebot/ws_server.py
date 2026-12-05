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
from datetime import UTC, datetime
from typing import Any

from connectors.inbound_access import source_allowed

from ling.ports.channel import ChannelConnector

logger = logging.getLogger("ling.connectors.onebot.ws_server")

# A single observer per reverse listener, not one SQL poll per frame or socket.
_GENERATION_CHECK_INTERVAL = 3.0
_GENERATION_LOOKUP_TIMEOUT = 2.0
_GENERATION_CLOSE_REASON = "onebot receiver generation changed"
_RECOVERY_REASONS = frozenset({
    "access_denied", "invalid_event", "message_id_invalid", "message_too_large",
    "receiver_mismatch", "receiver_not_bound", "receiver_unverified", "recall_invalid",
    "source_invalid", "storage_unavailable", "transport_unverified",
})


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
        source_ips: str = "",
        trusted_instance_key: tuple[str, str] | None = None,
    ) -> None:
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
        self._generation_sockets: dict[Any, int | None] = {}
        self._generation_lookup_failed = False
        self._generation_reconnects = 0
        self._last_heartbeat_at: str | None = None
        self._last_heartbeat_reported_online: bool | None = None
        self._last_message_frame_at: str | None = None
        self._last_recovery_accepted_at: str | None = None
        self._last_recovery_rejection_at: str | None = None
        self._last_recovery_reason: str | None = None
        self._processing_frames = 0
        self._last_processing_completed_at: str | None = None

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
        if auth.lower().startswith("bearer ") and auth[7:].strip() == self.token:
            return True
        if "access_token=" in (path or ""):
            from urllib.parse import parse_qs, urlparse

            query = parse_qs(urlparse(path).query)
            if (query.get("access_token") or [""])[0] == self.token:
                return True
        return False

    # ------------------------------------------------------------ 单条消息

    async def handle_raw(self, raw: str | bytes, *, recovery_transport_verified: bool = False,
                         recovery_connection_epoch: int | None = None) -> dict | None:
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

        self.received += 1
        post_type = payload.get("post_type")
        now = datetime.now(UTC).isoformat()
        if post_type == "meta_event" and payload.get("meta_event_type") == "heartbeat":
            self._last_heartbeat_at = now
            reported_status = payload.get("status")
            online = reported_status.get("online") if isinstance(reported_status, dict) else None
            self._last_heartbeat_reported_online = online if isinstance(online, bool) else None
        if post_type == "message":
            self._last_message_frame_at = now
        self._processing_frames += 1
        try:
            result = await process_inbound_payload(
                self._app,
                self._connector,
                payload,
                trusted_instance_key=self._trusted_instance_key,
                recovery_transport_verified=recovery_transport_verified,
                recovery_connection_epoch=recovery_connection_epoch,
            )
        except Exception as exc:  # noqa: BLE001 - 单条失败不能断连接
            # Some nested exceptions contain platform payloads or secrets.
            logger.warning("WS 入站处理失败（连接保持）: %s", type(exc).__name__)
            self.last_error = f"intake_failed:{type(exc).__name__}"
            return {"accepted": False, "reason": "处理失败"}
        finally:
            self._processing_frames -= 1
            self._last_processing_completed_at = datetime.now(UTC).isoformat()

        if result.get("recovery"):
            if result.get("accepted"):
                self._last_recovery_accepted_at = self._last_processing_completed_at
            else:
                self._last_recovery_rejection_at = self._last_processing_completed_at
                reason = result.get("reason")
                self._last_recovery_reason = (
                    reason if isinstance(reason, str) and reason in _RECOVERY_REASONS else "not_admitted"
                )

        # **成功路径也要留一行**。
        #
        # 这一行不是可有可无：之前"入站到底通没通"排查了很久，原因就是
        # 消息处理成功时**什么日志都没有**——我一直在 grep 一个不存在的行，
        # 于是把"已经通了"误判成"帧根本没到"。心跳（meta_event）刷屏的时候
        # 尤其容易看不出来。
        if post_type == "message" and not result.get("recovery"):
            logger.info(
                "WS 入站消息：user=%s group=%s → %s（%s）",
                payload.get("user_id"),
                payload.get("group_id"),
                result.get("accepted"),
                str(result.get("reason") or result.get("decision") or "")[:60],
            )
        return result

    # ------------------------------------------------------------ 连接处理

    def _recovery_scope(self) -> tuple[str, str] | None:
        settings = getattr(getattr(self._app, "state", None), "settings", None)
        trusted = self._trusted_instance_key
        if (self.token and trusted and trusted[0] == "onebot" and settings is not None
                and trusted[1] in getattr(settings, "onebot_recovery_instances", ())):
            return settings.actor_id, trusted[1]
        return None

    async def _current_generation(self, scope: tuple[str, str]) -> int | None:
        from ling.kernel.onebot_recovery import capture_receiver_epoch

        try:
            async with asyncio.timeout(_GENERATION_LOOKUP_TIMEOUT):
                epoch = await capture_receiver_epoch(*scope)
        except Exception as exc:  # noqa: BLE001 - no epoch proof means no reconnect decision
            if not self._generation_lookup_failed:
                logger.warning("OneBot recovery WS generation unavailable type=%s", type(exc).__name__)
            self._generation_lookup_failed = True
            return None
        self._generation_lookup_failed = False
        return epoch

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
            if current is None:
                # Before initial binding or during a DB failure, keep the original
                # intake fence, and don't induce an unbounded reconnect storm.
                continue
            outdated = [socket for socket, epoch in candidates if epoch != current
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
        headers_ci = {str(k).lower(): v for k, v in headers.items()}
        recovery_verified = bool(self.token and callable(matches) and matches(headers_ci.get("x-self-id")))
        recovery_epoch = None
        scope = self._recovery_scope() if recovery_verified else None
        if scope is not None:
            recovery_epoch = await self._current_generation(scope)
            # The epoch stays immutable. Reconnect on a verified change rather than
            # silently promoting an earlier socket to another receiver generation.
            self._generation_sockets[ws] = recovery_epoch
        self.clients += 1
        logger.info("NapCat 已连入 OneBot WS 服务端（当前 %d 个连接）", self.clients)
        try:
            async for raw in ws:
                await self.handle_raw(
                    raw, recovery_transport_verified=recovery_verified and recovery_epoch is not None,
                    recovery_connection_epoch=recovery_epoch,
                )
        except asyncio.CancelledError:
            raise
        except Exception as exc:  # noqa: BLE001 - 单个连接出错不影响其它
            self.last_error = f"connection_closed:{type(exc).__name__}"
            logger.warning("OneBot WS 连接异常结束：%s", self.last_error)
        finally:
            self._generation_sockets.pop(ws, None)
            self.clients = max(0, self.clients - 1)
            logger.info("NapCat 断开 OneBot WS 服务端（剩余 %d 个连接）", self.clients)

    # ------------------------------------------------------------ 启停

    async def start(self) -> None:
        """启动监听；入站来源和可选 Token 在连接时校验。"""
        import websockets

        self._server = await websockets.serve(self._handler, self.host, self.port)
        if self._recovery_scope() is not None:
            self._generation_watch = asyncio.create_task(
                self._watch_recovery_generation(), name="onebot-reverse-generation",
            )
        logger.info("OneBot WS 服务端已监听 ws://%s:%d", self.host, self.port)

    async def stop(self) -> None:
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
            logger.info("OneBot WS 服务端已停止")

    def status(self) -> dict:
        return {
            "host": self.host,
            "port": self.port,
            "clients": self.clients,
            "received": self.received,
            "token_configured": bool(self.token),
            "last_error": self.last_error,
            "inbound": {
                "last_heartbeat_at": self._last_heartbeat_at,
                "last_heartbeat_reported_online": self._last_heartbeat_reported_online,
                "last_message_frame_at": self._last_message_frame_at,
                "processing_frames": self._processing_frames,
                "last_processing_completed_at": self._last_processing_completed_at,
                "last_recovery_accepted_at": self._last_recovery_accepted_at,
                "last_recovery_rejection_at": self._last_recovery_rejection_at,
                "last_recovery_reason": self._last_recovery_reason,
                "generation_lookup_failed": self._generation_lookup_failed,
                "generation_reconnects": self._generation_reconnects,
            },
        }


__all__ = ["OneBotWsServer"]
