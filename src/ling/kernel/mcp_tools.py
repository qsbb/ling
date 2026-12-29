"""Authenticated MCP calls bound to one private turn and one server grant."""

from __future__ import annotations

import asyncio
import json
import time
from dataclasses import replace
from datetime import timedelta

from jsonschema import Draft202012Validator
from sqlalchemy import select
from sqlalchemy.exc import IntegrityError

from ling.capabilities.mcp_client import (
    MCP_SERVERS_FILENAME,
    McpHttpClient,
    McpServerStore,
    check_tool_execution_policy,
)
from ling.capabilities.tools import ToolHandler, ToolRisk, ToolSpec
from ling.config import Settings
from ling.infra.db import session_scope
from ling.infra.models import Message, Operation, Turn, User, Window, utcnow
from ling.infra.security import SecretBox
from ling.kernel.mcp_execution import (
    McpExchange,
    Unavailable,
    catalogue,
    current_grant,
    enabled_grants,
    from_source,
    grant_fingerprint,
)
from ling.kernel.mcp_execution import digest as _digest
from ling.kernel.mcp_execution import restricted_schema as _schema
from ling.kernel.mcp_execution import validate_session as validate_session
from ling.kernel.tool_scope import external_allowed
from ling.kernel.tool_view import EMERGENCY_STOP_FILENAME, EmergencyStopRegistry
from ling.ops.diagnostics import record

KIND = "mcp.call"
WAIT = "awaiting_confirmation"
WAIT_DETAIL = "待本人在「工具与插件」确认。工具尚未执行，没有发出请求，也没有得到结果。"
TTL = timedelta(minutes=10)


def _binding(window: Window) -> str:
    return _digest([window.actor_id, window.subject_id, window.channel, window.visibility, window.trusted_instance_key,
                    window.platform_account_ref, window.connector_window_ref])


def _reply(state: str, data: str = "", *, truncated: bool = False) -> str:
    flags = {"truncated": True, "upstream_truncated": True} if truncated else {}
    return json.dumps({"status": state, "data": data, **flags}, ensure_ascii=False)


def _page(receipt: dict, start: int, limit: int) -> str:
    """Pack a whole JSON object. Offsets count decoded characters, not escape sequences."""
    text = receipt["data"]

    def pack(end: int) -> str:
        return json.dumps({
            **receipt, "data": text[start:end], "start": start, "end": end, "total_chars": len(text),
            "truncated": True, "next_start": end if end < len(text) else None,
        }, ensure_ascii=False, separators=(",", ":"))

    lo, hi = start, min(start + limit, len(text))
    while lo < hi:
        mid = (lo + hi + 1) // 2
        if len(pack(mid)) <= limit:
            lo = mid
        else:
            hi = mid - 1
    return pack(lo)


async def _check(db, settings: Settings, p: dict, subject: str, *, review: bool = False):
    if not await external_allowed(
        db, actor=settings.actor_id, window_id=p["source"], subject=subject,
        revision=p["revision"], privacy_revision=p["privacy_revision"],
    ):
        raise Unavailable()
    window = await db.get(Window, p["source"])
    turn = await db.get(Turn, p["turn"], populate_existing=True)
    if (not window or _binding(window) != p["binding"] or not turn or turn.window_id != window.id
            or turn.attempt != 1 or turn.state not in ("streaming", "completed")):
        raise Unavailable()
    if await db.scalar(select(Message.id).where(
        Message.turn_id == turn.id, Message.window_id == window.id, Message.role == "user",
        Message.retracted_at.is_not(None) | Message.recalled_at.is_not(None),
    ).limit(1)):
        raise Unavailable()
    if review and not await db.scalar(select(User.id).where(
        User.subject_id == subject, User.role == "owner", User.disabled.is_(False),
    ).limit(1)):
        raise Unavailable()
    stops = EmergencyStopRegistry(settings.data_dir / EMERGENCY_STOP_FILENAME)
    if not p.get("permit") or stops.permit(window.id) != p["permit"]:
        raise Unavailable()
    return current_grant(settings, p)


async def current_bindings(settings: Settings, window: Window, names: set[str]) -> dict[str, str]:
    """Only retain previously validated signatures with identical grant and window bindings."""
    store = McpServerStore(settings.data_dir / MCP_SERVERS_FILENAME)
    permit = EmergencyStopRegistry(settings.data_dir / EMERGENCY_STOP_FILENAME).permit(window.id)
    if not permit or not store.path.is_file():
        return {}
    binding = _binding(window)

    def read():
        return {
            name: _digest([binding, permit, grant_fingerprint(server, grant)])
            for server in store.list_servers()
            for grant, name in enabled_grants(server)
            if name in names
        }

    return await asyncio.to_thread(read)


async def project(settings: Settings, window: Window, turn_id: str, text: str,
                  privacy_revision: int, *, readers: dict[str, tuple[ToolSpec, ToolHandler]] | None = None,
                  ) -> list[tuple[ToolSpec, ToolHandler]]:
    """Local catalogue only. Dispatch checks the live schema before submitting any arguments."""
    store = McpServerStore(settings.data_dir / MCP_SERVERS_FILENAME)
    if not store.path.is_file() or not text.strip():
        return []
    permit = EmergencyStopRegistry(settings.data_dir / EMERGENCY_STOP_FILENAME).permit(window.id)
    if not permit:
        return []
    subject = window.subject_id
    binding = _binding(window)
    common = {
        "source": window.id, "binding": binding, "turn": turn_id,
        "revision": window.external_tools_revision, "privacy_revision": privacy_revision,
        "channel": window.channel, "permit": permit,
    }

    def read() -> list[tuple[ToolSpec, ToolHandler]]:
        result: list[tuple[ToolSpec, ToolHandler]] = []
        for server, grant, schema, tool_id in catalogue(store):
            params = {
                **common, "server": server.id, "name": grant.name,
                "fingerprint": grant_fingerprint(server, grant),
            }

            note = "提交后需在工具与插件确认。" if grant.requires_confirmation else ""
            spec = ToolSpec(
                tool_id=tool_id, version="1.0.0", risk=ToolRisk.external_call, reversible=False,
                requires_confirmation=False, model_callable=True, idempotent=False, action_receipt=True,
                timeout_seconds=18, input_schema=schema, output_untrusted=True,
                binding_revision=_digest([binding, permit, params["fingerprint"]]),
                description=f"外部 MCP · {grant.name}。{grant.description[:240]} 只使用本条消息中的参数。{note}",
            )
            async def handle(args: dict, p=params, tool=spec) -> str:
                raw = await _propose(settings, p, subject, args, text)
                if len(raw) <= tool.model_result_chars:
                    return raw
                receipt = json.loads(raw)
                if receipt.get("status") != "succeeded":
                    return raw

                async def read_receipt(query: dict) -> str:
                    start = query.get("start")
                    if type(start) is not int or not 0 <= start < len(receipt["data"]):
                        return _reply("denied", "回执位置无效")
                    try:
                        async with session_scope() as db:
                            await _check(db, settings, p, subject)
                    except Exception:
                        return _reply("denied")
                    return _page({**receipt, "status": "observed"}, start, tool.model_result_chars)

                if readers is not None:
                    # One operation per grant and turn. After success this exact
                    # name only reads that receipt, under the original live grant.
                    readers[tool.tool_id] = (replace(
                        tool, risk=ToolRisk.read_only, idempotent=True, reversible=True,
                        description="仅查看本轮已执行操作的回执，不会再次调用外部服务。start 是字符位置，可用 next_start 续读。",
                        input_schema={"type": "object", "properties": {
                            "start": {"type": "integer", "minimum": 0, "maximum": len(receipt["data"]) - 1},
                        }, "required": ["start"], "additionalProperties": False},
                    ), read_receipt)
                return _page(receipt, 0, tool.model_result_chars)

            result.append((spec, handle))
        return result

    # Keep parsing, schema validation and binding fingerprints off the event loop.
    return await asyncio.to_thread(read)


async def _propose(settings: Settings, p: dict, subject: str, args: dict, text: str) -> str:
    if len(json.dumps(args)) > 4096:
        return _reply("denied", "参数只能取自当前消息")
    op_id = "mcp_" + _digest([settings.actor_id, p["source"], p["turn"], p["server"], p["name"]])[:48]
    try:
        async with session_scope() as db:
            _, grant, _ = await _check(db, settings, p, subject)
            decision = check_tool_execution_policy(grant, channel=p["channel"], confirmed=False)
            if grant.input_schema is not None:
                schema = _schema(grant.input_schema)
                if not Draft202012Validator(schema).is_valid(args):
                    return _reply("denied", "工具参数无效")
                if not from_source(args, text, schema):
                    return _reply("denied", "参数只能取自当前消息")
            if not decision.allowed:
                if decision.decision not in {"needs_confirmation", "requires_web_confirmation"}:
                    return _reply("denied")
                await _check(db, settings, p, subject, review=True)
            # One claim per registered action and turn, including timeouts and cancellations.
            payload = dict(p)
            if not decision.allowed:
                sealed = SecretBox(settings).encrypt(json.dumps(args, allow_nan=False))
                payload.update(sealed=sealed, digest=_digest([op_id, p, sealed]))
            db.add(Operation(id=op_id, kind=KIND, actor_id=settings.actor_id, subject_id=subject,
                             state="dispatching" if decision.allowed else WAIT, payload=payload))
    except IntegrityError:
        record("tool", "mcp", "skipped", owner_only=True, operation_id=op_id,
               stage="claim", code="duplicate", executed=False)
        return _reply("rejected", "本轮已有此工具的请求，未重复提交")
    except Exception:  # Never put a third party exception, URL or header into model context.
        return _reply("denied")
    if not decision.allowed:
        record("tool", "mcp", "waiting", owner_only=True, operation_id=op_id,
               stage="confirmation", code="awaiting_confirmation", executed=False)
        return _reply(WAIT, WAIT_DETAIL)
    return await _dispatch(settings, op_id, p, subject, args, confirmed=False)


async def _dispatch(settings, op_id, p, subject, args, *, confirmed: bool) -> str:
    async def check_turn():
        async with session_scope() as db:
            return await _check(db, settings, p, subject, review=confirmed)

    async def authorize(schema: dict) -> bool:
        async with session_scope() as db:
            await _check(db, settings, p, subject, review=confirmed)
            # Includes legacy unbound grants and approvals after a delay.
            inputs = await db.scalars(select(Message.text).where(
                Message.turn_id == p["turn"], Message.window_id == p["source"], Message.role == "user",
            ))
            return any(from_source(args, original, schema) for original in inputs)

    exchange = McpExchange()
    started = time.monotonic()
    record("tool", "mcp", "started", owner_only=True, operation_id=op_id, stage=exchange.stage)
    try:
        await exchange.run(
            settings, p, args, client=McpHttpClient(), confirmed=confirmed, timeout=14,
            before_connect=check_turn, authorize=authorize, operation_id=op_id,
        )
    finally:
        record("tool", "mcp", exchange.state, owner_only=True, operation_id=op_id,
               stage=exchange.stage, code=exchange.code, duration_ms=int((time.monotonic() - started) * 1000),
               executed=True if exchange.stage == "receipt" else None if exchange.sent else False)
        async with session_scope() as db:
            op = await db.get(Operation, op_id, with_for_update=True)
            if op and op.state == "dispatching":
                op.state = exchange.state
    return _reply(exchange.state, exchange.text, truncated=exchange.truncated)


def status(op: Operation) -> str:
    if op.state == WAIT and op.created_at + TTL <= utcnow():
        return "expired"
    if op.state == "dispatching" and op.updated_at + timedelta(seconds=30) <= utcnow():
        return "unknown"
    return op.state


async def visible_status(db, settings: Settings, op: Operation) -> str:
    state = status(op)
    if state == WAIT:
        if not op.subject_id:
            return "expired"
        try:
            await _check(db, settings, op.payload, op.subject_id, review=True)
        except (ValueError, OSError):
            return "expired"
    return state


async def review(settings: Settings, op_id: str, subject: str, *, decision: str = "", digest: str = "") -> dict:
    async with session_scope() as db:
        op = await db.get(Operation, op_id, with_for_update=True)
        if not op or op.kind != KIND or op.actor_id != settings.actor_id or op.subject_id != subject:
            raise Unavailable()
        p = dict(op.payload)
        if status(op) != WAIT or (decision and digest != p.get("digest")):
            raise Unavailable()
        if decision == "cancel":
            op.state = "cancelled"
            op.payload = {k: v for k, v in p.items() if k != "sealed"}
            record("tool", "mcp", "cancelled", owner_only=True, operation_id=op_id,
                   stage="confirmation", executed=False)
            return {"status": "cancelled"}
        server, grant, _ = await _check(db, settings, p, subject, review=True)
        args = json.loads(SecretBox(settings).decrypt(p["sealed"]))
        if not decision:
            return {"server": server.name, "name": grant.name, "arguments": args, "digest": p["digest"]}
        if decision != "confirm" or not grant.requires_confirmation:
            raise Unavailable()
        op.state = "dispatching"
        op.payload = {k: v for k, v in p.items() if k != "sealed"}
    record("tool", "mcp", "observed", owner_only=True, operation_id=op_id,
           stage="confirmation", code="authorization_confirmed", executed=False)
    receipt = await _dispatch(settings, op_id, p, subject, args, confirmed=True)
    return {"status": json.loads(receipt)["status"]}
