"""Borrow the API process's already authenticated OneBot connection on this host."""

from __future__ import annotations

import asyncio
import os
import secrets
import time
from typing import Any

from sqlalchemy import select, text

from ling.capabilities import onebot_ipc_wire as wire
from ling.capabilities.onebot_ipc_client import (
    _LIMITS,
    WorkerConnector,
    WorkerTransport,
    _route,
    worker_status,
)
from ling.capabilities.onebot_ipc_wire import Rejected, require
from ling.config import Settings
from ling.infra.db import independent_session_scope, session_scope
from ling.infra.models import ConnectorConfigHead, ConnectorInstance, Operation, Window
from ling.infra.security import SecretBox
from ling.ports.channel import ChannelError, ChannelErrorKind
from ling.settings import connector_overrides as overrides

WS_MODES = {"forward_ws", "reverse_ws"}
REPORT_EVERY = 3.0
REPORT_TTL = REPORT_EVERY * 5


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
