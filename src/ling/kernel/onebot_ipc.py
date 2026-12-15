"""Borrow the API process's already authenticated OneBot connection on this host."""

from __future__ import annotations

import asyncio
import os
import secrets
import time
from dataclasses import asdict
from typing import Any

from pydantic import TypeAdapter
from sqlalchemy import select, text

from ling.config import Settings
from ling.contracts.v1 import DeliveryReceipt
from ling.infra.db import independent_session_scope, session_scope
from ling.infra.models import ConnectorConfigHead, ConnectorInstance, Operation, Window
from ling.infra.security import SecretBox
from ling.kernel import onebot_ipc_wire as wire
from ling.kernel.onebot_ipc_effects import source
from ling.kernel.onebot_ipc_wire import Rejected, require
from ling.ports.channel import ChannelError, ChannelErrorKind, OutboundMessage, ReceiptQuery
from ling.settings import connector_overrides as overrides

WS_MODES = {"forward_ws", "reverse_ws"}
REPORT_EVERY = 3.0
REPORT_TTL = REPORT_EVERY * 5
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


async def _published(route: dict) -> None:
    instance = route["instance"]
    async with independent_session_scope() as db:
        acquired = await db.scalar(
            text("SELECT pg_try_advisory_xact_lock_shared(hashtext(:name))"),
            {"name": f"connector:onebot:{instance}"},
        )
        require(acquired)
        row = await db.get(ConnectorInstance, ("onebot", instance))
        require(
            (row is None and instance == "default")
            or (row is not None and row.enabled and not row.deleted_at)
        )
        head = await db.get(ConnectorConfigHead, ("onebot", instance))
        require(not head or not head.candidate_revision_id)
        require(route["revision"] == (head.generation if head else 0))


class ApiBridge:
    def __init__(self, app: Any):
        self.app = app
        self.settings: Settings = app.state.settings
        self.owner = wire.Owner(self.settings)
        self.boot = secrets.token_hex(32)
        self.server: asyncio.Server | None = None
        self.tasks: set[asyncio.Task] = set()
        self.reports: dict[tuple[str, str], tuple[float, str, str]] = {}
        self.probes: dict[str, float] = {}

    async def start(self) -> None:
        if self.settings.node_role != "hub" or os.name != "posix":
            return
        try:
            path = self.owner.acquire()
            self.key = wire.secret(self.settings, "authentication")
            self.server = await asyncio.start_unix_server(self._accept, path, start_serving=False)
            path.chmod(0o600)
            self.owner.inode = wire.validate_socket(path).st_ino
            await self.server.start_serving()
        except (OSError, ValueError, ImportError, NotImplementedError, Rejected):
            await self.stop()

    async def stop(self) -> None:
        if self.server:
            self.server.close()
            await self.server.wait_closed()
            self.server = None
        for task in tuple(self.tasks):
            task.cancel()
        if self.tasks:
            await asyncio.wait(tuple(self.tasks), timeout=wire.HANDSHAKE)
        self.owner.release()

    def _accept(self, reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        if len(self.tasks) >= 8:
            writer.close()
            return
        task = asyncio.create_task(self._exchange(reader, writer))
        self.tasks.add(task)
        task.add_done_callback(self.tasks.discard)

    async def _exchange(self, reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        try:
            async with asyncio.timeout(wire.LIFETIME + wire.HANDSHAKE):
                peer, key = await wire.authenticate(
                    reader, writer, boot=self.boot, key=self.key, server=True
                )
                header = await wire.read(reader, key=key)
                kind = header["kind"]
                require(kind in _LIMITS)
                route = header["route"]
                request = header["id"]
                require(type(request) is str and len(request) == 64)
                deadline = header["deadline"]
                timeout = wire.remaining(deadline)
                async with asyncio.timeout(timeout):
                    payload = await wire.read(reader, key=key, limit=_LIMITS[kind])
                    try:
                        data = await self._execute(
                            route, kind, header.get("session"), payload, peer, deadline
                        )
                        result: dict = {"data": data}
                    except ChannelError as exc:
                        result = {"error": exc.kind.value}
                    except Rejected:
                        result = {"error": ChannelErrorKind.unauthorized.value}
                    await wire.write(
                        writer,
                        {"id": request, "session": header.get("session"), **result},
                        key=key,
                        limit=wire.MAX_RESPONSE,
                    )
        except Exception:
            # Do not expose a malformed peer's bytes or platform response in logs.
            pass
        finally:
            writer.close()

    def _resolve(self, route: dict) -> tuple[Any, str]:
        runtime = self.app.state.connector_runtime
        instance = route["instance"]
        connector = runtime.connector("onebot", instance)
        require(connector and getattr(connector, "_ling_runtime_active", True))
        require(getattr(connector, "_ling_config_generation", 0) == route["revision"])
        values = runtime.snapshot("onebot", instance)
        require(values and route == _route(self.settings, instance, route["revision"], values))
        require(route["account"] and route["account"] == connector.configured_account_id)
        require(route["namespace"] == connector.instance_id)
        transport = connector.ws_transport
        require(transport and transport.ready and transport.connection_id)
        return connector, transport.connection_id

    async def _execute(
        self, route: dict, kind: str, session: str | None, payload: dict, peer: str, deadline: float
    ) -> dict:
        from ling.kernel.onebot_ipc_actions import execute

        await _published(route)
        connector, active = self._resolve(route)
        if kind == "report":
            await self._report(route, connector, active, peer, deadline)
            return {}
        require(route["mode"] in WS_MODES)
        if kind == "inspect":
            return {"session": active}
        require(session == active)

        async def validate() -> None:
            await _published(route)
            current, connection = self._resolve(route)
            require(current is connector and connection == active)
            wire.remaining(deadline)

        token = wire.dispatch_guard.set((active, deadline))
        try:
            return await execute(self.settings, connector, route, kind, payload, validate, deadline)
        finally:
            wire.dispatch_guard.reset(token)

    async def _report(
        self, route: dict, connector: Any, active: str, peer: str, deadline: float
    ) -> None:
        instance = route["instance"]
        if route["mode"] == "legacy" and not self.probes.get(instance):
            return
        previous = self.reports.get((instance, peer))
        now = time.monotonic()
        if (
            not previous
            or previous[1:] != (active, route["fingerprint"])
            or previous[0] <= self.probes.get(instance, 0)
            or now - previous[0] > REPORT_TTL
        ):
            answer = await connector.ws_transport.call(
                "get_login_info", {}, timeout=wire.remaining(deadline)
            )
            require(
                answer.get("status") == "ok"
                and type(answer.get("retcode")) is int
                and answer["retcode"] == 0
                and isinstance(answer.get("data"), dict)
            )
            actual = answer["data"].get("user_id")
            require(
                type(actual) in (int, str)
                and str(actual).isascii()
                and str(actual).isdecimal()
                and not str(actual).startswith("0")
                and str(actual) == route["account"]
            )
            require(self._resolve(route) == (connector, active))
        self.reports[(instance, peer)] = now, active, route["fingerprint"]
        self.reports = {k: v for k, v in self.reports.items() if now - v[0] < REPORT_TTL * 4}

    def status(self, instance: str) -> str:
        if self.server is None:
            return "incompatible"
        reports = [v for (name, _), v in self.reports.items() if name == instance]
        if not reports:
            return "unconfirmed"
        fresh = [row for row in reports if time.monotonic() - row[0] < REPORT_TTL]
        if not fresh:
            return "disconnected"
        runtime = self.app.state.connector_runtime
        connector = runtime.connector("onebot", instance)
        transport = getattr(connector, "ws_transport", None)
        if not transport or not transport.ready:
            return "disconnected"
        values = runtime.snapshot("onebot", instance)
        fingerprint = _route(self.settings, instance, 0, values)["fingerprint"]
        if any(fp != fingerprint for _, _, fp in fresh):
            return "incompatible"
        if not all(
            cid == transport.connection_id and stamp > self.probes.get(instance, 0)
            for stamp, cid, _ in fresh
        ):
            return "unconfirmed"
        return "ready"


async def start_api_bridge(app: Any) -> None:
    app.state.onebot_ipc = ApiBridge(app)
    await app.state.onebot_ipc.start()


def worker_status(app: Any, instance_id: str) -> str:
    bridge = getattr(app.state, "onebot_ipc", None)
    return bridge.status(instance_id) if bridge else "unconfirmed"


async def check_worker(app: Any, instance_id: str) -> bool:
    bridge = getattr(app.state, "onebot_ipc", None)
    if not bridge or not bridge.server:
        return False
    started = bridge.probes[instance_id] = time.monotonic()
    try:
        async with asyncio.timeout(REPORT_EVERY * 2):
            while worker_status(app, instance_id) != "ready":
                await asyncio.sleep(0.1)
            return True
    except TimeoutError:
        return False
    finally:
        if bridge.probes.get(instance_id) == started:
            bridge.probes.pop(instance_id)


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


async def _routes(settings: Settings) -> list[dict]:
    from ling.capabilities.channels import onebot_config

    async with session_scope() as db:
        rows = list(
            await db.scalars(select(ConnectorInstance).where(ConnectorInstance.scope == "onebot"))
        )
        ids = [r.instance_id for r in rows if r.enabled and r.deleted_at is None]
        if not any(r.instance_id == "default" for r in rows):
            ids.append("default")
        result = []
        for instance in ids:
            resolved = await overrides.resolve_field_values(
                db,
                scope="onebot",
                instance_id=instance,
                settings=settings,
                onebot=onebot_config(),
                include_secrets=True,
                box=SecretBox(settings),
            )
            values = resolved.fields_by_key()
            if values.get("LING_ONEBOT_SELF_ID") and (
                values.get("LING_ONEBOT_TRANSPORT") in WS_MODES
                or values.get("LING_ONEBOT_WS_PORT")
                or values.get("LING_ONEBOT_WS_URL")
            ):
                result.append(_route(settings, instance, resolved.generation, values))
        return result


async def report_worker(settings: Settings) -> None:
    while True:
        try:
            if settings.node_role == "hub" and os.name == "posix":
                wire.endpoint(settings)
                routes = await _routes(settings)
                await asyncio.gather(
                    *(
                        WorkerTransport(settings, route).request("report", {}, REPORT_EVERY)
                        for route in routes
                    ),
                    return_exceptions=True,
                )
        except Exception:
            # IPC is optional for legacy HTTP. No sensitive connection details in logs.
            pass
        await asyncio.sleep(REPORT_EVERY)


async def route_tool(settings: Settings, operation_id: str) -> bool:
    """Dispatch one already reserved operation on its owning process, never on both."""
    from ling.capabilities.channels import load_window_connector
    from ling.kernel.channel_actions import KIND

    async with session_scope() as db:
        op = await db.get(Operation, operation_id)
        if (
            op is None
            or op.actor_id != settings.actor_id
            or op.kind != KIND
            or op.state != "reserved"
        ):
            return False
        window = await db.get(Window, op.payload.get("target"))
        if window is None or window.channel != "onebot" or not window.trusted_instance_key:
            return False
    connector = await load_window_connector(
        "onebot", window.platform_reference, instance_key=window.trusted_instance_key
    )
    if not isinstance(connector, WorkerConnector):
        return False
    await connector.transport.request("tool", {"operation": operation_id}, wire.LIFETIME)
    return True
