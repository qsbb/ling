"""Authenticated MCP calls bound to one private turn and one server grant."""

from __future__ import annotations

import asyncio
import hashlib
import json
import re
import time
from datetime import timedelta
from typing import Any

from jsonschema import Draft202012Validator, SchemaError
from sqlalchemy import select
from sqlalchemy.exc import IntegrityError

from ling.capabilities.mcp_client import (
    MCP_SERVERS_FILENAME,
    McpHttpClient,
    McpServerRecord,
    McpServerStore,
    McpToolGrant,
    check_tool_execution_policy,
)
from ling.capabilities.tools import ToolHandler, ToolRisk, ToolSpec
from ling.config import Settings
from ling.infra.db import session_scope
from ling.infra.models import Message, Operation, Turn, User, Window, utcnow
from ling.infra.security import SecretBox
from ling.kernel.tool_scope import external_allowed
from ling.kernel.tool_view import EMERGENCY_STOP_FILENAME, EmergencyStopRegistry
from ling.models.http_evidence import transport_code
from ling.ops.diagnostics import record

KIND = "mcp.call"
WAIT = "awaiting_confirmation"
TTL = timedelta(minutes=10)


class Unavailable(ValueError):
    pass


def _digest(value) -> str:
    return hashlib.sha256(json.dumps(value, sort_keys=True, allow_nan=False).encode()).hexdigest()


def _binding(window: Window) -> str:
    return _digest([window.actor_id, window.subject_id, window.channel, window.visibility, window.trusted_instance_key,
                    window.platform_account_ref, window.connector_window_ref])


def grant_fingerprint(server: McpServerRecord, grant: McpToolGrant) -> str:
    return _digest([server.id, server.endpoint, server.generation, server.auth_header_name, grant.model_dump()])


def _schema(schema: dict) -> dict:
    # Do not let a remote schema trigger reference resolution or inject arbitrary regexes.
    def check(value: Any, depth: int = 0) -> None:
        if depth > 10:
            raise Unavailable()
        if isinstance(value, dict):
            for key, child in value.items():
                if key in {"$ref", "$dynamicRef", "$recursiveRef", "pattern", "patternProperties"}:
                    raise Unavailable()
                check(child, depth + 1)
        elif isinstance(value, list):
            for child in value:
                check(child, depth + 1)

    if len(json.dumps(schema)) > 12000 or schema.get("type", "object") != "object":
        raise Unavailable()
    check(schema)
    result = {"type": "object", "properties": {}, **schema, "additionalProperties": False}
    try:
        Draft202012Validator.check_schema(result)
    except SchemaError as exc:
        raise Unavailable() from exc
    return result


def from_source(value: Any, text: str, schema: Any) -> bool:
    """A plugin may receive selected parameters from this message, never inferred history."""
    rule = schema if isinstance(schema, dict) else {}
    if isinstance(value, dict):
        # Schema field names are fixed. A dynamic key (e.g. a tag) is itself user data.
        fields = rule.get("properties", {})
        return all(
            (key in fields or key in text)
            and from_source(item, text, fields.get(key, rule.get("additionalProperties")))
            for key, item in value.items()
        )
    if isinstance(value, list):
        prefix = rule.get("prefixItems", [])
        return all(from_source(item, text, prefix[i] if i < len(prefix) else rule.get("items"))
                   for i, item in enumerate(value))
    if isinstance(value, bool) or value is None:
        return True
    return str(value) in text


def _reply(state: str, data: str = "") -> str:
    return json.dumps({"status": state, "data": data}, ensure_ascii=False)


def current_grant(settings: Settings, p: dict) -> tuple[McpServerRecord, McpToolGrant, dict]:
    store = McpServerStore(settings.data_dir / MCP_SERVERS_FILENAME)
    server = store.get_server(p["server"])
    if not server or not server.enabled:
        raise Unavailable()
    grants = [grant for grant in server.tools if grant.name == p["name"]]
    if len(grants) != 1 or not grants[0].enabled or grant_fingerprint(server, grants[0]) != p["fingerprint"]:
        raise Unavailable()
    return server, grants[0], store.get_auth_headers(server.id)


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


def catalogue(store: McpServerStore):
    """Yield only enabled grants with a unique name and locally usable schema."""
    for server in store.list_servers():
        if not server.enabled:
            continue
        for grant in server.tools:
            if not grant.enabled or sum(t.name == grant.name for t in server.tools) != 1:
                continue
            try:
                schema = _schema(grant.input_schema or {}) if grant.input_schema is not None else {"type": "object"}
            except (ValueError, RecursionError, TypeError):
                continue
            slug = re.sub("[^A-Za-z0-9_-]", "_", grant.name)[:32]
            tool_id = f"mcp_{slug}_{_digest([server.id, grant.name])[:16]}"
            yield server, grant, schema, tool_id


def validate_session(listing, grant: McpToolGrant, args: dict):
    """Use the same live schema check for immediate and durable calls."""
    actual = [t for t in listing.tools if t.name == grant.name]
    if len(actual) != 1:
        raise Unavailable()
    schema = _schema(actual[0].input_schema)
    if grant.input_schema is not None and schema != _schema(grant.input_schema):
        raise Unavailable()
    if not Draft202012Validator(schema).is_valid(args):
        raise Unavailable()
    return schema


def project(settings: Settings, window: Window, turn_id: str, text: str,
            privacy_revision: int) -> list[tuple[ToolSpec, ToolHandler]]:
    """Local catalogue only. Dispatch checks the live schema before submitting any arguments."""
    store = McpServerStore(settings.data_dir / MCP_SERVERS_FILENAME)
    if not store.path.is_file() or not text.strip():
        return []
    permit = EmergencyStopRegistry(settings.data_dir / EMERGENCY_STOP_FILENAME).permit(window.id)
    if not permit:
        return []
    result: list[tuple[ToolSpec, ToolHandler]] = []
    subject = window.subject_id
    for server, grant, schema, tool_id in catalogue(store):
        params = {
            "server": server.id, "name": grant.name, "fingerprint": grant_fingerprint(server, grant),
            "source": window.id, "binding": _binding(window), "turn": turn_id,
            "revision": window.external_tools_revision, "privacy_revision": privacy_revision,
            "channel": window.channel, "permit": permit,
        }

        async def handle(args: dict, p=params) -> str:
            return await _propose(settings, p, subject, args, text)

        note = "提交后需在工具与插件确认。" if grant.requires_confirmation else ""
        spec = ToolSpec(
            tool_id=tool_id, version="1.0.0", risk=ToolRisk.external_call, reversible=False,
            requires_confirmation=False, model_callable=True, idempotent=False, action_receipt=True,
            timeout_seconds=18, input_schema=schema, output_untrusted=True,
            description=f"外部 MCP · {grant.name}。{grant.description[:240]} 只使用本条消息中的参数。{note}",
        )
        result.append((spec, handle))
    return result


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
        return _reply(WAIT, "尚未执行，可在「工具与插件」核对并确认。")
    return await _dispatch(settings, op_id, p, subject, args, confirmed=False)


async def _dispatch(settings, op_id, p, subject, args, *, confirmed: bool) -> str:
    state = "failed"
    text = ""
    sent = False
    stage = "recheck"
    code = ""
    started = time.monotonic()
    record("tool", "mcp", "started", owner_only=True, operation_id=op_id, stage=stage)
    try:
        async with asyncio.timeout(14):
            async with session_scope() as db:
                server, grant, headers = await _check(db, settings, p, subject, review=confirmed)
            client = McpHttpClient()
            stage = "handshake"
            listing, session_id = await client.open_session(server.endpoint, headers=headers, timeout=5)
            stage = "validate"
            schema = validate_session(listing, grant, args)
            stage = "recheck"
            async with session_scope() as db:
                _, current, live_headers = await _check(db, settings, p, subject, review=confirmed)
                # Also covers old grants without a saved schema and confirmations after a delay.
                inputs = await db.scalars(select(Message.text).where(
                    Message.turn_id == p["turn"], Message.window_id == p["source"], Message.role == "user",
                ))
                if not any(from_source(args, original, schema) for original in inputs):
                    raise Unavailable()
                if live_headers != headers or not check_tool_execution_policy(
                    current, channel=p["channel"], confirmed=confirmed,
                ).allowed:
                    raise Unavailable()
            if session_id:
                headers["Mcp-Session-Id"] = session_id
            stage = "dispatch"
            record("tool", "mcp", "started", stage=stage, owner_only=True,
                   operation_id=op_id, timeout_ms=8000)
            sent = True
            result = await client.call_tool(server.endpoint, grant.name, args, headers=headers, timeout=8)
            stage = "receipt"
            state = "failed" if result.is_error else "succeeded"
            code = "tool_error" if result.is_error else ""
            if not result.is_error:
                text = result.text[:1600]
    except Unavailable:
        state = "denied"
        code = "recheck"
    except (Exception, asyncio.CancelledError) as exc:
        state = "unknown" if sent else "failed"
        code = transport_code(exc.__cause__ or exc)
        if isinstance(exc, asyncio.CancelledError):
            code = "cancelled"
            raise
    finally:
        record("tool", "mcp", state, owner_only=True, operation_id=op_id, stage=stage, code=code,
               duration_ms=int((time.monotonic() - started) * 1000),
               executed=True if stage == "receipt" else None if sent else False)
        async with session_scope() as db:
            op = await db.get(Operation, op_id, with_for_update=True)
            if op and op.state == "dispatching":
                op.state = state
    return _reply(state, text)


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
