"""Typed client of the API process’s OneBot channel."""

from __future__ import annotations

import asyncio
import secrets
from dataclasses import asdict
from typing import Any

from pydantic import TypeAdapter

from ling.capabilities import onebot_ipc_wire as wire
from ling.capabilities.onebot_ipc_effects import source
from ling.capabilities.onebot_ipc_wire import require
from ling.config import Settings
from ling.contracts.v1 import DeliveryReceipt
from ling.ports.channel import ChannelError, ChannelErrorKind, OutboundMessage, ReceiptQuery
from ling.settings import connector_overrides as overrides

_BOOT = secrets.token_hex(32)
_OUTBOUND = TypeAdapter(OutboundMessage)
_LIMITS = {
    "inspect": 1024,
    "report": 1024,
    "read": 2048,
    "send": wire.MAX_FRAME,
    "receipt": 1024,
    "tool": 1024,
}


def _route(settings: Settings, instance: str, generation: int, values: dict) -> dict:
    active = overrides.onebot_active_values(values)
    return {
        "actor": settings.actor_id,
        "instance": instance,
        "mode": values.get("LING_ONEBOT_TRANSPORT") or "legacy",
        "namespace": values.get("LING_ONEBOT_INSTANCE_ID"),
        "account": values.get("LING_ONEBOT_SELF_ID"),
        "revision": generation,
        "fingerprint": wire.proof(wire.secret(settings, "config"), active),
    }


def worker_status(app: Any, instance_id: str) -> str:
    bridge = getattr(app.state, "onebot_ipc", None)
    return bridge.status(instance_id) if bridge else "unconfirmed"


class WorkerTransport:
    def __init__(self, settings: Settings, route: dict):
        self.settings = settings
        self.route = route
        self.connection_id: str | None = None
        self.server: str | None = None

    @property
    def ready(self) -> bool:
        return self.connection_id is not None

    async def request(self, kind: str, payload: dict, timeout: float = 15.0) -> dict:
        deadline = wire.deadline_after(timeout)
        request = secrets.token_hex(32)
        writer = None
        attempted = False
        try:
            async with asyncio.timeout(wire.remaining(deadline)):
                path = wire.endpoint(self.settings)
                reader, writer = await asyncio.open_unix_connection(path)
                peer, key = await wire.authenticate(
                    reader,
                    writer,
                    boot=_BOOT,
                    server=False,
                    key=wire.secret(self.settings, "authentication"),
                )
                require(self.server is None or self.server == peer)
                self.server = peer
                await wire.write(
                    writer,
                    {
                        "kind": kind,
                        "id": request,
                        "deadline": deadline,
                        "session": self.connection_id,
                        "route": self.route,
                    },
                    key=key,
                )
                attempted = kind in {"send", "tool"}
                await wire.write(writer, payload, key=key, limit=_LIMITS[kind])
                result = await wire.read(reader, key=key, limit=wire.MAX_RESPONSE)
                require(result.get("id") == request and result.get("session") == self.connection_id)
                if "error" in result:
                    raise ChannelError(
                        ChannelErrorKind(result["error"]), "后台调用未获确认，请核对连接与权限"
                    )
                require(isinstance(result.get("data"), dict))
                return result["data"]
        except ChannelError:
            raise
        except Exception:
            if attempted:
                raise ChannelError(
                    ChannelErrorKind.uncertain, "后台未收到执行回执，暂不重发"
                ) from None
            raise ChannelError(ChannelErrorKind.unreachable, "当前实例的后台连接尚未就绪") from None
        finally:
            if writer:
                writer.close()

    async def call(
        self, action: str, params: dict, *, timeout: float, bounded: bool = False
    ) -> dict:
        # No raw catalog actions. Worker tool jobs are delegated by committed operation ID.
        if action not in {"get_login_info", "get_version_info"} or params:
            raise ChannelError(ChannelErrorKind.unsupported, "后台不支持直接调用这个操作")
        return await self.request(
            "read", {"query": "account" if action == "get_login_info" else "version"}, timeout
        )


class WorkerConnector:
    """Preserve all existing capability and pre-send probes. No second connection."""

    _onebot_worker = True

    def __init__(self, connector: Any, transport: WorkerTransport):
        self.inner = connector
        self.transport = transport
        connector.bind_ws(transport)

    def __getattr__(self, name: str) -> Any:
        return getattr(self.inner, name)

    async def send(self, message: OutboundMessage) -> DeliveryReceipt:
        origin = source.get()
        if not origin:
            raise ChannelError(ChannelErrorKind.unauthorized, "后台发送缺少已认领的来源")
        outgoing = _OUTBOUND.dump_python(message, mode="json")
        for attachment in outgoing["attachments"]:
            if attachment["kind"] == "audio":
                attachment["ref"] = "message:" + origin.message_id
        data = await self.transport.request(
            "send",
            {"message": outgoing, "source": asdict(origin)},
            self.inner._config.timeout_seconds,
        )
        return DeliveryReceipt.model_validate(data)

    async def query_receipt(self, query: ReceiptQuery) -> DeliveryReceipt:
        data = await self.transport.request(
            "receipt", {"operation": query.operation_id}, self.inner._config.timeout_seconds
        )
        return DeliveryReceipt.model_validate(data)


async def worker_connector(
    connector: Any, settings: Settings, instance: str, generation: int, values: dict
) -> WorkerConnector:
    transport = WorkerTransport(settings, _route(settings, instance, generation, values))
    transport.connection_id = (await transport.request("inspect", {}, wire.HANDSHAKE))["session"]
    connector._ling_instance_key = ("onebot", instance)
    connector._ling_config_generation = generation
    return WorkerConnector(connector, transport)
