"""正向 WS 客户端。单连接收发和兼容模式共用入站入口。"""

from __future__ import annotations

import asyncio
import contextlib
import json
import logging
import random

from websockets.asyncio.client import connect

from ling.kernel.group_arrivals import receive_in_order
from ling.ports.channel import ChannelConnector

from .ws_session import MAX_FRAME, Session, WsTransport


class _DirectConnect(connect):
    """Never forward a configured token or an account header on redirect."""

    def process_redirect(self, exc: Exception) -> Exception:
        return exc


logger = logging.getLogger("ling.connectors.onebot.ws")

# 断线重连的退避：从 2 秒起翻倍，封顶 60 秒。
# 不固定 5 秒的原因是 NapCat 重启时会在几十秒内反复拒绝连接，
# 固定间隔会把日志刷满。
RECONNECT_MIN = 2.0
RECONNECT_MAX = 60.0


class OneBotWsClient:
    """连到 NapCat 的 wsServer，把收到的事件交给统一受理入口。"""

    def __init__(
        self,
        *,
        url: str,
        app: object,
        connector: ChannelConnector,
        trusted_instance_key: tuple[str, str] | None = None,
        reconnect_min: float = RECONNECT_MIN,
        reconnect_max: float = RECONNECT_MAX,
    ) -> None:
        self.url = url
        self.transport = WsTransport(connector, reverse=False)
        self._app = app
        self._connector = connector
        self._trusted_instance_key = trusted_instance_key
        # 机器人自己的 QQ 号。OneBot 反向 WS 的握手头，缺了它 NapCat 会把这个
        # 连接当成"只调 API、不收事件"的客户端——**消息事件一条都不会推过来**，
        # 只有心跳。实测：不带 X-Client-Role 时只收到 meta_event。
        cfg = getattr(connector, "_config", None)
        self._token = getattr(cfg, "ws_client_token", None)
        self.self_id = str(getattr(cfg, "self_id", "") or "")
        self._min = reconnect_min
        self._max = reconnect_max
        self.connected = False
        self.received = 0
        self.last_error: str | None = None
        self._task: asyncio.Task | None = None

    # ------------------------------------------------------------ 单条消息

    async def handle_raw(self, raw: str | bytes, *, session: Session | None = None) -> dict | None:
        """解析一条原始帧并处理。返回受理结果（非事件帧返回 None）。

        单独抽出来是为了能测：不需要真开 socket 就能验证"坏 JSON 不炸、
        事件走统一入口"。
        """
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
        from ling.ops import diagnostics as diag

        connection = self.transport.connection_id
        with diag.scope(
            fresh=True, instance_id=self._trusted_instance_key[1] if self._trusted_instance_key else None,
            connection_id=diag.digest_ref(connection) if connection else None,
        ):
            try:
                return await process_inbound_payload(
                    self._app,
                    self._connector,
                    payload,
                    trusted_instance_key=self._trusted_instance_key,
                    recovery_transport_verified=bool(
                        session and self.transport.current is session and self.transport.ready
                        and session.verified and notice_kind(payload)
                    ),
                )
            except Exception as exc:  # noqa: BLE001 - 单条失败不能断连接
                # 一条消息处理失败就断线重连的话，同一条坏消息会把连接打成死循环。
                logger.warning("WS 入站处理失败：%s", type(exc).__name__)
                diag.record("platform", "inbound", "failed", stage="dispatch", code="inbound_processing_failed")
                self.last_error = type(exc).__name__
                return {"accepted": False, "reason": "处理失败"}

    # ------------------------------------------------------------ 连接循环

    async def run(self) -> None:
        """永久运行：连上就收，断了就退避重连。取消时干净退出。"""

        delay = self._min
        while True:
            try:
                headers = {"X-Client-Role": "Universal"}
                if self.self_id:
                    headers["X-Self-ID"] = self.self_id
                if self._token and not self.transport.legacy:
                    headers["Authorization"] = f"Bearer {self._token}"
                async with _DirectConnect(
                    self.url,
                    max_size=MAX_FRAME,
                    ping_interval=20,
                    ping_timeout=20,
                    additional_headers=headers,
                ) as ws:
                    self.connected = True
                    async with self.transport.connect(ws) as events:
                        if events is not None:
                            delay = self._min
                            logger.info("OneBot 正向 WS 已连接")
                            await receive_in_order(events, lambda raw: self.handle_raw(raw, session=events))
            except asyncio.CancelledError:
                self.connected = False
                logger.info("OneBot WS 客户端已停止")
                raise
            except Exception as exc:  # noqa: BLE001 - 任何异常都重连
                self.connected = False
                self.last_error = type(exc).__name__
                logger.warning(
                    "OneBot WS 断开（%s），%.0f 秒后重连", self.last_error, delay
                )
            finally:
                self.connected = False
            await asyncio.sleep(delay * random.uniform(0.8, 1.0))
            delay = min(self._max, delay * 2)

    def start(self) -> None:
        self._task = asyncio.create_task(self.run(), name="onebot-ws")

    async def stop(self) -> None:
        await self.transport.stop()
        if self._task is not None and not self._task.done():
            self._task.cancel()
            # 停机路径不抛：任务可能已因连接错误结束，也可能刚好在处理消息。
            with contextlib.suppress(asyncio.CancelledError, Exception):
                await self._task

    def status(self) -> dict:
        return {
            "url_configured": bool(self.url),
            "connected": self.connected,
            "received": self.received,
            "last_error": self.last_error,
        }


__all__ = ["RECONNECT_MAX", "RECONNECT_MIN", "OneBotWsClient"]
