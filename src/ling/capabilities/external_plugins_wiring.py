"""Wiring helpers: register external plugin tools and parse explicit plugin commands.

These helpers live in ``capabilities`` but are called only from ``kernel/turn.py``
after the audience/policy gate has decided that external tools are allowed.
They never choose endpoints from chat text or model arguments.
"""

from __future__ import annotations

import json
import re
from typing import Any

from ling.capabilities.external_plugins_client import HostStateEffects
from ling.capabilities.external_plugins_service import (
    COMMAND_PREFIX,
    ExternalPluginService,
    PluginServiceError,
    _as_list,
    allows,
    host_state_access,
    to_public,
)
from ling.capabilities.tools import ToolHandler, ToolRisk, ToolSpec
from ling.infra.db import session_scope, short_session_scope
from ling.infra.models import ExternalPluginRow

EXPLICIT_COMMAND_PATTERN = re.compile(
    rf"^{re.escape(COMMAND_PREFIX)}\s+([a-z][a-z0-9_]{{0,39}}(?:\.[a-z][a-z0-9_]{{0,39}})*)\s+([a-z][a-z0-9_]{{0,63}})\s+(.+)$"
)
MAX_COMMAND_INPUT = 2000


def parse_external_command(text: str) -> tuple[str, str, str] | None:
    """Parse ``/plugincmd <plugin_id> <command> <text>`` exactly.

    The plugin id and command are identifiers, never URLs; the trailing text is
    the only user-provided value forwarded to the plugin.
    """
    match = EXPLICIT_COMMAND_PATTERN.fullmatch(text.strip())
    if match is None:
        return None
    plugin_id, command, value = match.groups()
    if not 0 < len(value.strip()) <= MAX_COMMAND_INPUT:
        return None
    return plugin_id, command, value.strip()


def external_tool_id(plugin: ExternalPluginRow, tool_name: str) -> str:
    """Stable ASCII native function name; preserve simple existing names and disambiguate normalisation."""
    import hashlib
    import re
    raw = f"plugin_{plugin.id.replace('.', '_')}_{tool_name}"
    wire = re.sub(r"[^A-Za-z0-9_-]","_",raw)
    if wire != raw or len(wire)>64:
        return wire[:44]+"_"+hashlib.sha256((plugin.id+"\0"+tool_name).encode()).hexdigest()[:18]
    return wire


def external_tool_spec(
    plugin: ExternalPluginRow, declaration: dict[str, Any]
) -> ToolSpec | None:
    """Build the spec only; handler is supplied by the caller's registry."""
    name = str(declaration.get("name") or "")
    schema = declaration.get("input_schema")
    if not name or not isinstance(schema, dict):
        return None
    writable = host_state_access(plugin, declaration) == "write"
    return ToolSpec(
        tool_id=external_tool_id(plugin, name),
        version=plugin.version,
        binding_revision=str(plugin.updated_at),
        description=str(declaration.get("description") or "")[:500],
        risk=ToolRisk.external_call if writable else ToolRisk.read_only,
        requires_confirmation=False,
        reversible=not writable,
        idempotent=not writable,
        action_receipt=writable,
        timeout_seconds=8.0,
        input_schema=schema,
        output_untrusted=True,
        model_callable=True,
        model_result_chars=3200,
    )


def external_tool_handler(plugin: ExternalPluginRow, spec: ToolSpec, name: str) -> ToolHandler:
    plugin_id, updated_at = plugin.id, plugin.updated_at

    async def handler(args: dict[str, Any]) -> str:
        async with session_scope() as session:
            service = ExternalPluginService(session)
            current = await service.get(plugin_id)
            if current is None or current.updated_at != updated_at:
                raise PluginServiceError("插件登记已变更")
            # This session has only read the registration. Keep its revision for the
            # host's per-operation check, but give the connection back before HTTP.
            await session.commit()
            effects = HostStateEffects()
            try:
                text = await service.invoke(
                    plugin=current,
                    method="tools.call",
                    params={"tool": name, "arguments": args},
                    effects=effects,
                )
            except PluginServiceError:
                if not spec.action_receipt or not (effects.failed or effects.writes):
                    raise
                # A later plugin failure cannot undo previously committed sets.
                status = "denied" if effects.denied and not effects.writes else "failed"
                text = ""
            else:
                if not spec.action_receipt:
                    return text
                status = "succeeded"
            return json.dumps({
                "status": status,
                "host_state": {"writes": effects.writes},
                "data": text,
            }, ensure_ascii=False)

    return handler


async def load_external_tools() -> list[tuple[ToolSpec, ToolHandler]]:
    definitions: list[tuple[ToolSpec, ToolHandler]] = []
    async with short_session_scope() as session:
        for plugin in await ExternalPluginService(session).enabled_plugins():
            if not allows(plugin, "tools"):
                continue
            for declaration in _declarations(plugin, "tools"):
                spec = external_tool_spec(plugin, declaration)
                if spec is not None:
                    definitions.append((spec, external_tool_handler(plugin, spec, declaration["name"])))
    return definitions


def find_command(plugin: ExternalPluginRow, name: str) -> dict[str, Any] | None:
    for declaration in _declarations(plugin, "commands"):
        if declaration.get("name") == name:
            return declaration
    return None


def _declarations(plugin: ExternalPluginRow, key: str) -> list[dict[str, Any]]:
    return [item for item in _as_list(getattr(plugin, key)) if isinstance(item, dict)]


def public_summary(plugin: ExternalPluginRow) -> str:
    """Bounded manifest summary for management views; no endpoint or secret."""
    view = to_public(plugin)
    return json.dumps(
        {
            "id": view["id"],
            "name": view["name"],
            "version": view["version"],
            "capabilities": view["granted_capabilities"],
        },
        ensure_ascii=False,
    )
