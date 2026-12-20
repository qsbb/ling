"""Live MCP tool sessions shared by chat and work. The caller owns its authorization."""

from __future__ import annotations

import asyncio
import hashlib
import json
import re
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from typing import Any

from jsonschema import Draft202012Validator, SchemaError

from ling.capabilities.mcp_client import (
    MCP_SERVERS_FILENAME,
    McpHttpClient,
    McpServerRecord,
    McpServerStore,
    McpToolGrant,
    check_tool_execution_policy,
    matches_input_schema,
)
from ling.config import Settings
from ling.models.http_evidence import transport_code
from ling.ops.diagnostics import record


class Unavailable(ValueError):
    pass


def digest(value) -> str:
    return hashlib.sha256(json.dumps(value, sort_keys=True, allow_nan=False).encode()).hexdigest()


def grant_fingerprint(server: McpServerRecord, grant: McpToolGrant) -> str:
    return digest([server.id, server.endpoint, server.generation, server.auth_header_name, grant.model_dump()])


def restricted_schema(schema: dict) -> dict:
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


def current_grant(settings: Settings, p: dict) -> tuple[McpServerRecord, McpToolGrant, dict]:
    store = McpServerStore(settings.data_dir / MCP_SERVERS_FILENAME)
    server = store.get_server(p["server"])
    if not server or not server.enabled:
        raise Unavailable()
    grants = [grant for grant in server.tools if grant.name == p["name"]]
    if len(grants) != 1 or not grants[0].enabled or grant_fingerprint(server, grants[0]) != p["fingerprint"]:
        raise Unavailable()
    return server, grants[0], store.get_auth_headers(server.id)


def catalogue(store: McpServerStore):
    """Yield only enabled grants with a unique name and locally usable schema."""
    for server in store.list_servers():
        if not server.enabled:
            continue
        for grant in server.tools:
            if not grant.enabled or sum(t.name == grant.name for t in server.tools) != 1:
                continue
            try:
                schema = restricted_schema(grant.input_schema or {}) if grant.input_schema is not None else {"type": "object"}
            except (ValueError, RecursionError, TypeError):
                continue
            slug = re.sub("[^A-Za-z0-9_-]", "_", grant.name)[:32]
            tool_id = f"mcp_{slug}_{digest([server.id, grant.name])[:16]}"
            yield server, grant, schema, tool_id


def validate_session(listing, grant: McpToolGrant, args: dict):
    """Use the same live schema check for immediate and durable calls."""
    actual = [t for t in listing.tools if t.name == grant.name]
    if len(actual) != 1 or not matches_input_schema(grant.input_schema, actual[0].input_schema):
        raise Unavailable()
    schema = restricted_schema(actual[0].input_schema)
    if not Draft202012Validator(schema).is_valid(args):
        raise Unavailable()
    return schema


@dataclass
class McpExchange:
    """Mutable progress for the caller's own settlement, including cancellation."""

    stage: str = "recheck"
    state: str = "failed"
    code: str = ""
    sent: bool = False
    text: str = ""
    truncated: bool = False

    async def run(
        self, settings: Settings, proof: dict, args: dict, *,
        client: McpHttpClient, confirmed: bool, timeout: float,
        authorize: Callable[[dict], Awaitable[bool]],
        before_connect: Callable[[], Awaitable[tuple[McpServerRecord, McpToolGrant, dict]]] | None = None,
        operation_id: str | None = None,
    ) -> None:
        """The caller owns its materials and any approval or durable send marker."""
        try:
            async with asyncio.timeout(timeout):
                if before_connect is None:
                    server, grant, headers = current_grant(settings, proof)
                else:
                    server, grant, headers = await before_connect()
                self.stage = "handshake"
                listing, session = await client.open_session(server.endpoint, headers=headers, timeout=5)
                self.stage = "validate"
                schema = validate_session(listing, grant, args)
                self.stage = "recheck"
                if not await authorize(schema):
                    raise Unavailable()
                # A grant may change while the caller reads materials or commits
                # its dispatch marker. Check it after the last such await.
                _, current, live_headers = current_grant(settings, proof)
                if live_headers != headers or not check_tool_execution_policy(
                    current, channel=proof["channel"], confirmed=confirmed,
                ).allowed:
                    raise Unavailable()
                if session:
                    headers["Mcp-Session-Id"] = session
                self.stage = "dispatch"
                if operation_id is not None:
                    record("tool", "mcp", "started", stage=self.stage, owner_only=True,
                           operation_id=operation_id, timeout_ms=8000)
                self.sent = True
                result = await client.call_tool(server.endpoint, grant.name, args, headers=headers, timeout=8)
                self.stage = "receipt"
                if result.is_error:
                    self.code = "tool_error"
                else:
                    self.state = "succeeded"
                    self.text = result.text[:1600]
                    self.truncated = len(result.text) > len(self.text)
        except Unavailable:
            self.state = "unknown" if self.sent else "denied"
            self.code = "recheck"
        except (Exception, asyncio.CancelledError) as exc:
            self.state = "unknown" if self.sent else "failed"
            self.code = transport_code(exc.__cause__ or exc)
            if isinstance(exc, asyncio.CancelledError):
                self.code = "cancelled"
                raise
