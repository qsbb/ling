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
from typing import Any

from connectors.inbound_access import source_allowed

from ling.ports.channel import ChannelConnector

logger = logging.getLogger("ling.connectors.onebot.ws_server")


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
            logger.exception("WS 入站处理失败（连接保持）")
            self.last_error = f"{type(exc).__name__}: {exc}"[:200]
            return {"accepted": False, "reason": "处理失败"}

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
        state = getattr(self._app, "state", None)
        settings = getattr(state, "settings", None)
        trusted = self._trusted_instance_key
        if (recovery_verified and trusted and settings is not None
                and trusted[1] in getattr(settings, "onebot_recovery_instances", ())):
            from ling.kernel.onebot_recovery import capture_receiver_epoch

            try:
                recovery_epoch = await capture_receiver_epoch(settings.actor_id, trusted[1])
            except Exception as exc:
                logger.warning("OneBot recovery WS generation unavailable type=%s", type(exc).__name__)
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
            self.last_error = f"{type(exc).__name__}: {exc}"[:200]
            logger.warning("OneBot WS 连接异常结束：%s", self.last_error)
        finally:
            self.clients = max(0, self.clients - 1)
            logger.info("NapCat 断开 OneBot WS 服务端（剩余 %d 个连接）", self.clients)

    # ------------------------------------------------------------ 启停

    async def start(self) -> None:
        """启动监听；入站来源和可选 Token 在连接时校验。"""
        import websockets

        self._server = await websockets.serve(self._handler, self.host, self.port)
        logger.info("OneBot WS 服务端已监听 ws://%s:%d", self.host, self.port)

    async def stop(self) -> None:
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
        }


__all__ = ["OneBotWsServer"]
