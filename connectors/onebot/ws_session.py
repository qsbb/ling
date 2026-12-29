"""OneBot Universal WS. Each connection owns its reader, pending calls and event queue."""

from __future__ import annotations

import asyncio
import contextlib
import json
import secrets
import time
from collections.abc import AsyncIterator
from dataclasses import dataclass, field
from datetime import UTC, datetime
from typing import Any

from ling.ops import diagnostics as diag
from ling.ports.channel import ChannelError, ChannelErrorKind

from .business import decode_download_stream
from .quoted_file import CONTROL_BYTES, MESSAGE_BYTES

MAX_FRAME = 16 * 1024 * 1024
MAX_QUEUED_BYTES = 16 * 1024 * 1024
MAX_PENDING = 64
MAX_EVENTS = 128
MAX_STREAM = 2 * 1024 * 1024
STREAMS = frozenset({"download_file_stream", "download_file_image_stream", "download_file_record_stream"})
SEND = frozenset({"send_msg", "send_private_msg", "send_group_msg",
                  "send_forward_msg", "send_group_forward_msg", "send_private_forward_msg"})


def _now() -> str:
    return datetime.now(UTC).isoformat()


def _id(value: Any, *, signed: bool = False) -> str | None:
    if type(value) not in (int, str):
        return None
    raw = str(value)
    number = raw.removeprefix("-") if signed else raw
    if not (0 < len(number) <= 32 and number.isascii() and number.isdecimal() and int(number)):
        return None
    return raw


def login_id(body: dict) -> str | None:
    data = body.get("data")
    if (body.get("status") == "ok" and type(body.get("retcode")) is int
            and body["retcode"] == 0 and isinstance(data, dict)):
        return _id(data.get("user_id"))
    return None


def _unavailable() -> ChannelError:
    return ChannelError(ChannelErrorKind.unreachable, "OneBot WS 连接尚未就绪")


def _failure(action: str, started: bool) -> ChannelError:
    if not started or action.startswith(("get_", "can_", "download_file")):
        return _unavailable()
    return ChannelError(ChannelErrorKind.uncertain, "OneBot WS 未确认执行结果，暂不重发")


@dataclass
class _Call:
    action: str
    future: asyncio.Future[dict]
    limit: int
    started: bool = False
    failure_code: str = ""
    frames: list[bytes] = field(default_factory=list)
    size: int = 0


class Session:
    def __init__(self, owner: WsTransport, socket: Any, asserted: str | None) -> None:
        self.owner = owner
        self.socket = socket
        self.asserted = asserted
        self.key = secrets.token_urlsafe(18)
        self.opened_at = datetime.now(UTC)
        self.verified_at: datetime | None = None
        self.closed_at: datetime | None = None
        self.unprocessed = 0
        self.closed = False
        self.verified = False
        self.last_probe = asyncio.get_running_loop().time()
        self.pending: dict[str, _Call] = {}
        self.writer = asyncio.Lock()
        self.events: asyncio.Queue[tuple[str | bytes, int] | None] = asyncio.Queue(MAX_EVENTS)
        self.event_bytes = self.write_bytes = 0

    def end(self) -> None:
        if self.closed:
            return
        self.closed = True
        self.closed_at = datetime.now(UTC)
        # An unprocessed frame may be a heartbeat. Report a coverage warning,
        # never count each frame as one lost chat message.
        if not self.owner.legacy:
            self.unprocessed += self.events.qsize()
        elif self.events.full():
            self.unprocessed += 1
        for call in self.pending.values():
            if not call.future.done():
                call.future.set_exception(_failure(call.action, call.started))
        if not self.owner.legacy:
            self.owner.invalidate()
        # Reserve space for an EOF marker even on overload.
        if self.events.full():
            self.events.get_nowait()
        self.events.put_nowait(None)

    async def __aiter__(self) -> AsyncIterator[str | bytes]:
        while (item := await self.events.get()) is not None:
            if self.closed and not self.owner.legacy:
                break
            raw, size = item
            self.event_bytes -= size
            yield raw

    async def request(self, action: str, params: dict, timeout: float, bounded: bool) -> dict:
        if self.closed:
            raise _unavailable()
        if len(self.pending) >= MAX_PENDING - (0 if action == "get_login_info" else 2):
            raise ChannelError(ChannelErrorKind.rate_limited, "OneBot 等待回执的请求过多")
        if action in STREAMS and sum(c.action in STREAMS for c in self.pending.values()) >= 2:
            raise ChannelError(ChannelErrorKind.rate_limited, "OneBot 文件流正忙")
        echo = secrets.token_urlsafe(24)
        payload = json.dumps({"action": action, "params": params, "echo": echo},
                             ensure_ascii=False, allow_nan=False, separators=(",", ":"))
        size = len(payload.encode())
        if size > MAX_FRAME:
            raise ChannelError(ChannelErrorKind.unsupported, "动作超过 OneBot WS 单帧限制")
        if self.write_bytes + size > MAX_QUEUED_BYTES:
            raise ChannelError(ChannelErrorKind.rate_limited, "OneBot 待写队列已满")
        limit = {"get_group_file_url": CONTROL_BYTES, "get_msg": MESSAGE_BYTES,
                 "get_forward_msg": 4 * 1024 * 1024}.get(action, MAX_STREAM if bounded else MAX_FRAME)
        call = _Call(action, asyncio.get_running_loop().create_future(), limit)
        self.write_bytes += size
        self.pending[echo] = call
        try:
            async with asyncio.timeout(timeout):
                async with self.writer:
                    from ling.capabilities import onebot_ipc_wire as wire
                    from ling.kernel.onebot_group_pilot import dispatch

                    # 排队和准备语音期间可能撤权。复用后台投递的授权检查，
                    # 等它完成后再检查连接与时限，直至写出前不再让出执行权。
                    check = wire.before_write.get()
                    if check is not None:
                        try:
                            await check()
                        except wire.Rejected:
                            raise wire.WriteBlocked(
                                ChannelErrorKind.unauthorized, "后台投递授权已失效"
                            ) from None
                    if self.closed or not self.owner.active(self) or (
                        action != "get_login_info" and not self.verified
                    ):
                        raise _unavailable()
                    guard = wire.dispatch_guard.get()
                    if guard and (self.key != guard[0] or time.monotonic() >= guard[1]):
                        raise ChannelError(ChannelErrorKind.rejected, "后台请求已过期或连接已变化")
                    pilot = dispatch.get()
                    if pilot and not pilot.current():
                        raise ChannelError(ChannelErrorKind.rejected, "当前群接收授权已失效")
                    call.started = True
                    await self.socket.send(payload)
                return await call.future
        except Exception as exc:
            failure = exc if isinstance(exc, ChannelError) else _failure(action, call.started)
            # Record in the requesting task. The socket reader is shared by unrelated calls.
            code = call.failure_code or ("timeout" if isinstance(exc, TimeoutError) else
                                         "connection_lost" if self.closed else failure.kind.value)
            diag.record(
                "platform", "ws", "unknown" if failure.kind is ChannelErrorKind.uncertain else "failed",
                stage="login" if action == "get_login_info" else "receipt" if call.started else "write",
                code=code, called=call.started, connection_id=diag.digest_ref(self.key),
                instance_id=getattr(self.owner.connector, "instance_id", None),
            )
            if failure is exc:
                raise
            raise failure from None
        finally:
            self.write_bytes -= size
            self.pending.pop(echo, None)
            if call.future.done() and not call.future.cancelled():
                call.future.exception()
            else:
                call.future.cancel()

    def _response(self, body: dict, size: int) -> None:
        echo = body.get("echo")
        call = self.pending.get(echo) if isinstance(echo, str) else None
        if not call or not call.started or call.future.done():
            return
        # 标准回执可不带 self_id。若显式给出了另一个账号，不能将其回执
        # 记到当前账号，也不能因为无法确认结果就重发已写出的消息。
        if not self.owner.legacy and "self_id" in body:
            account = self.owner.expected or self.asserted or login_id(body)
            if not account or _id(body["self_id"]) != account:
                call.failure_code = "account_mismatch"
                self.owner.block("account_mismatch")
                self.owner.connector._login_account_mismatch = True
                self.end()
                return
        data = body.get("data")
        # Each upload request receives exactly one acknowledgement, including
        # peers which mark the acknowledgement as a stream frame.
        marker = body.get("stream", "normal-action")
        upload_frame = call.action == "upload_file_stream" and marker == "stream-action"
        if (size > call.limit or ("action" in body and body["action"] != call.action)
                or (call.action not in STREAMS and marker != "normal-action" and not upload_frame)):
            call.failure_code = "invalid_receipt"
            call.future.set_exception(_failure(call.action, True))
            return
        if call.action in STREAMS and body.get("status") == "ok":
            call.size += size
            if (call.size > MAX_STREAM or len(call.frames) >= 260 or not isinstance(data, dict)
                    or body.get("stream") != "stream-action"):
                call.future.set_exception(ChannelError(ChannelErrorKind.uncertain, "文件流格式或大小异常"))
                return
            call.frames.append(json.dumps(body, ensure_ascii=False).encode())
            if data.get("data_type") != "file_complete":
                return
            try:
                body["data"] = decode_download_stream(b"\n".join(call.frames))
            except ChannelError as exc:
                call.future.set_exception(exc)
                return
        if (call.action == "get_login_info" and not self.owner.legacy
                and not self.owner.identify(self, login_id(body))):
            call.future.set_exception(_unavailable())
            self.end()
            return
        if (call.action in SEND and body.get("status") == "ok"
                and type(body.get("retcode")) is int and body["retcode"] == 0):
            if not isinstance(data, dict) or not _id(data.get("message_id"), signed=True):
                call.failure_code = "missing_message_id"
                call.future.set_exception(_failure(call.action, True))
                return
            self.owner.actions["last_confirmed_send_at"] = _now()
        call.future.set_result(body)

    async def monitor(self) -> None:
        # Never count traffic or ping/pong as evidence of a logged-in account.
        while not self.closed:
            await asyncio.sleep(30)
            if self.closed or not self.verified or asyncio.get_running_loop().time() - self.last_probe < 30:
                continue
            try:
                await self.request("get_login_info", {}, self.owner.connector._config.timeout_seconds, False)
            except ChannelError:
                if not self.closed:
                    self.owner.block("login_failed")
                    self.end()
                    await self.socket.close(code=1012, reason="identity check failed")
                return

    async def read(self) -> None:
        try:
            async for raw in self.socket:
                if self.closed:
                    return
                size = len(raw.encode()) if isinstance(raw, str) else len(raw)
                if size > MAX_FRAME:
                    self.owner.reason = "frame_too_large"
                    break
                try:
                    body = json.loads(raw)
                except (ValueError, RecursionError, UnicodeError):
                    continue
                if not isinstance(body, dict):
                    continue
                if "post_type" not in body:
                    self._response(body, size)
                    if self.closed:
                        break
                    continue
                if "retcode" in body or "echo" in body and "status" in body:
                    continue
                if not self.owner.legacy:
                    if not self.verified or not self.owner.published.is_set():
                        continue
                    if _id(body.get("self_id")) != self.owner.expected:
                        self.owner.block("account_mismatch")
                        break
                    if body.get("post_type") == "meta_event" and body.get("meta_event_type") == "heartbeat":
                        self.owner.inbound["last_heartbeat_at"] = _now()
                        status = body.get("status")
                        if isinstance(status, dict) and status.get("online") is False:
                            self.owner.block("account_offline")
                            break
                if body.get("post_type") == "message" and body.get("message_type") in ("private", "group"):
                    self.owner.inbound[f"last_{body['message_type']}_at"] = _now()
                if self.events.full() or self.event_bytes + size > MAX_QUEUED_BYTES:
                    self.unprocessed += 1
                    self.owner.reason = "event_queue_full"
                    self.owner.gaps += 1
                    break
                self.events.put_nowait((raw, size))
                self.event_bytes += size
        except Exception:
            self.owner.reason = "connection_lost"
        finally:
            self.end()



class WsTransport:
    """One endpoint per connector. Legacy endpoints may only be probed explicitly."""

    def __init__(self, connector: Any, *, reverse: bool) -> None:
        self.connector = connector
        config = getattr(connector, "_config", None)
        self.expected = str(getattr(config, "self_id", "") or "")
        self.legacy = getattr(config, "transport", "legacy") == "legacy"
        self.reverse = reverse
        self.sessions: set[Session] = set()
        self.stopped = False
        self.phase = "listening" if reverse else "dialing"
        self.identity = "unverified"
        self.reason: str | None = None
        self.account_id: str | None = None
        self.actions: dict[str, Any] = {}
        self.inbound: dict[str, Any] = {}
        self.gaps = 0
        self.verified = asyncio.Event()
        self.published = asyncio.Event()
        if not getattr(connector, "_ling_ws_candidate", False):
            self.published.set()
        bind = getattr(connector, "bind_ws", None)
        if callable(bind) and (reverse or getattr(connector, "ws_transport", None) is None):
            bind(self)

    def active(self, session: Session) -> bool:
        return (not self.stopped and session in self.sessions and not session.closed
                and getattr(self.connector, "_ling_runtime_active", True) is not False)

    @property
    def current(self) -> Session | None:
        if len(self.sessions) == 1:
            session = next(iter(self.sessions))
            if self.active(session):
                return session
        return None

    @property
    def ready(self) -> bool:
        session = self.current
        return bool(session and self.published.is_set() and (self.legacy or session.verified))

    @property
    def connection_id(self) -> str | None:
        session = self.current
        return session.key if session else None

    def status(self) -> dict:
        phase = self.phase if self.published.is_set() else "verifying"
        return dict(phase=phase, identity=self.identity, reason=self.reason, account_id=self.account_id,
                    actions={"read_probe": "unknown", "last_confirmed_send_at": None, **self.actions},
                    inbound={"last_private_at": None, "last_group_at": None, "gaps": self.gaps, **self.inbound})

    def block(self, reason: str) -> None:
        self.reason = reason
        self.phase = "blocked"
        self.identity = "mismatch" if reason == "account_mismatch" else "unverified"
        self.actions["read_probe"] = "failed"

    def identify(self, session: Session, actual: str | None) -> bool:
        if not actual:
            self.block("login_failed")
            return False
        if (session.asserted and session.asserted != actual) or (self.expected and self.expected != actual):
            self.block("account_mismatch")
            self.connector._login_account_mismatch = True
            return False
        self.account_id = actual
        self.actions["read_probe"] = "ok"
        if not self.expected:
            self.phase, self.identity = "awaiting_owner", "pending"
        else:
            self.phase, self.identity = "ready", "matched"
            session.verified = True
            session.verified_at = session.verified_at or datetime.now(UTC)
            self.connector._login_account_mismatch = False
            self.verified.set()
        return True

    def invalidate(self) -> None:
        self.connector._health_cache = None
        self.connector._recovery_receiver_cache = None
        self.connector._pilot_identity_revision = getattr(self.connector, "_pilot_identity_revision", 0) + 1
        self.verified.clear()
        if self.phase != "blocked":
            self.phase, self.identity = "disconnected", "unverified"
            self.account_id = None

    async def call(self, action: str, params: dict, *, timeout: float, bounded: bool = False) -> dict:
        session = self.current
        if not session or not self.ready or (self.legacy and action != "get_login_info"):
            raise _unavailable()
        return await session.request(action, params, timeout, bounded)

    @contextlib.asynccontextmanager
    async def connect(self, ws: Any, *, asserted: str | None = None,
                      role: str = "") -> AsyncIterator[Session | None]:
        if self.stopped or (not self.legacy and self.sessions):
            await ws.close(code=1008, reason="busy")
            yield None
            return
        if not self.legacy and role and role.lower() != "universal":
            self.block("role_unsupported")
            await ws.close(code=1008, reason="universal required")
            yield None
            return
        session = Session(self, ws, asserted)
        self.sessions.add(session)
        self.phase = "ready" if self.legacy else "verifying"
        self.identity, self.reason, self.account_id = "unverified", None, None
        self.actions, self.inbound = {}, {}
        reader = asyncio.create_task(session.read(), name="onebot-reader")
        monitor: asyncio.Task | None = None
        try:
            if not self.legacy:
                try:
                    await session.request("get_login_info", {}, self.connector._config.timeout_seconds, False)
                except ChannelError:
                    if self.phase != "blocked":
                        self.block("login_failed")
                    await ws.close(code=1008, reason="login verification failed")
                    yield None
                    return
                try:
                    async with asyncio.timeout(self.connector._config.timeout_seconds):
                        await self.published.wait()
                except TimeoutError:
                    await ws.close(code=1012, reason="activation pending")
                    yield None
                    return
                if not self.active(session):
                    yield None
                    return
                if session.verified:
                    monitor = asyncio.create_task(session.monitor(), name="onebot-account-check")
            await self._observe(session)
            with diag.scope(fresh=True, connection_id=diag.digest_ref(session.key),
                            instance_id=getattr(self.connector, "instance_id", None)):
                diag.record("platform", "connection", "succeeded", stage="connected")
                try:
                    yield session
                finally:
                    diag.record("platform", "connection", "cancelled" if self.stopped else "unknown",
                                stage="disconnected", code="stopped" if self.stopped else "connection_lost")
        finally:
            session.end()
            if monitor is not None:
                monitor.cancel()
                with contextlib.suppress(asyncio.CancelledError, Exception):
                    await monitor
            reader.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await reader
            self.sessions.discard(session)
            if self.legacy and not self.sessions:
                self.phase = "disconnected"
            await self._observe(session)

    async def _observe(self, session: Session) -> None:
        observe = getattr(self.connector, "_ling_link_observer", None)
        if callable(observe):
            await observe(session, self.reason, self.stopped)

    async def stop(self) -> None:
        self.stopped = True
        self.published.set()
        peers = tuple(self.sessions)
        for session in peers:
            session.end()
        if peers:
            await asyncio.gather(*(s.socket.close(code=1012, reason="service restart") for s in peers),
                                 return_exceptions=True)
