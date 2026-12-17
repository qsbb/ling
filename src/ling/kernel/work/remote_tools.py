"""Background offers are fresh, private and approved per call. Chat grants are never replayed."""

from __future__ import annotations

import asyncio
import json
from dataclasses import dataclass
from urllib.parse import urlsplit

from sqlalchemy import select

from ling.capabilities.mcp_client import (
    MCP_SERVERS_FILENAME,
    McpHttpClient,
    McpServerStore,
    check_tool_execution_policy,
)
from ling.capabilities.tool_plugins import ToolPlugin, load_tool_plugins, register_tool_plugin
from ling.capabilities.tools import ToolOutcome, ToolRegistry
from ling.domains.work.service import UNKNOWN, attempts, digest, ensure, policy
from ling.infra.models import User, Window, utcnow
from ling.kernel import mcp_tools
from ling.kernel.work import external


@dataclass(frozen=True)
class Offer:
    card: dict
    destination: str
    name: str
    plugin: ToolPlugin | None = None
    server: dict | None = None


def destination(endpoint):
    url = urlsplit(endpoint)
    if url.username is not None or url.query or url.fragment:
        return None
    return f"{url.scheme}://{url.netloc}"


def configured(settings, enabled, scope):
    if "http" in enabled:
        try:
            plugins = load_tool_plugins(settings.data_dir)
        except ValueError:
            plugins = ()
        for plugin in plugins:
            if not plugin.enabled or not plugin.model_callable:
                continue
            registry = ToolRegistry()
            register_tool_plugin(registry, plugin, text="", natural=True)
            spec = registry.spec(plugin.tool_id)
            yield Offer(
                {
                    "id": plugin.tool_id,
                    "kind": "http",
                    "version": digest([plugin.model_dump(), scope]),
                    "purpose": plugin.name,
                    "schema": spec.input_schema,
                    "approval": True,
                },
                destination(plugin.endpoint),
                plugin.name,
                plugin=plugin,
            )
    if "mcp" in enabled:
        store = McpServerStore(settings.data_dir / MCP_SERVERS_FILENAME)
        try:
            for server, grant, schema, name in mcp_tools.catalogue(store):
                dest = destination(server.endpoint)
                if grant.input_schema is None or not dest:
                    continue
                proof = {
                    "server": server.id,
                    "channel": scope["channel"],
                    "name": grant.name,
                    "fingerprint": mcp_tools.grant_fingerprint(server, grant),
                }
                yield Offer(
                    {
                        "id": name,
                        "kind": "mcp",
                        "version": digest([proof, scope]),
                        "purpose": f"{grant.name} · {grant.description[:240]}",
                        "schema": schema,
                        "approval": True,
                    },
                    dest,
                    f"{server.name} / {grant.name}",
                    server=proof,
                )
        except (OSError, ValueError, RecursionError):
            return


async def offers(db, w, settings):
    if not w.window_id or not w.subject_id or w.source["kind"] not in {"chat", "owner"}:
        return []
    rev, options = await policy(db, w.actor_id)
    if not options.enabled or not options.background_tools:
        return []
    scope = await external.scope(db, w)
    if scope is None or not await db.scalar(
        select(User.id)
        .where(User.subject_id == w.subject_id, User.role == "owner", User.disabled.is_(False))
        .limit(1)
    ):
        return []
    window = await db.get(Window, w.window_id)
    scope.update(policy=rev, channel=window.channel)
    # Advertise only complete schemas, without remote URLs, headers or session data.
    result = []
    size = 0
    for offer in configured(settings, options.background_tools, scope):
        length = len(json.dumps(offer.card, ensure_ascii=False))
        if size + length <= 16000 and len(result) < 24:
            result.append(offer)
            size += length
    return result


def from_request(w, args, schema):
    return len(json.dumps(args)) <= 4096 and any(
        text and mcp_tools.from_source(args, text, schema)
        for text in (
            w.objective,
            w.requirements,
            w.progress.get("material"),
            w.progress.get("answer"),
        )
    )


def signature(a):
    p = a.package
    return digest(
        [
            a.id,
            a.work_id,
            a.revision,
            a.epoch,
            p["definition"],
            p["input_digest"],
            p["tool"],
            p["args"],
            p["permit"],
            # Preserve already approved requests that did not have this field.
            *([{"rewrite": True}] if p.get("rewrite") is True else []),
        ]
    )


async def propose(db, w, item, args):
    ensure(from_request(w, args, item["schema"]), "参数只能取自委托人提供的原文")
    key = digest([item["kind"], item["id"], args])
    for other in await attempts(db, w):
        if other.runner == "tool" and other.package.get("effect") == key:
            ensure(other.state not in UNKNOWN, "上次执行结果未知，不能重复外送")
            ensure(other.revision != w.revision or other.state != "succeeded", "已有本次调用结果")
    return key


async def binding(db, w, a, settings):
    p = a.package
    if not p.get("effect") or p.get("request") != signature(a):
        return None
    for offer in await offers(db, w, settings):
        if (
            offer.card["id"] == p["tool"]
            and digest(offer.card) == p["definition"]
            and from_request(w, p["args"], offer.card["schema"])
        ):
            return offer
    return None


async def execute(settings, call, offer, mark):
    """Recheck all grants after discovery, then commit the dispatch marker before sending arguments."""
    p = call.package
    sent = False
    try:
        async with asyncio.timeout(18):
            if offer.plugin:
                registry = ToolRegistry()
                register_tool_plugin(
                    registry,
                    offer.plugin,
                    text=p["args"]["text"],
                    natural=True,
                    data_dir=settings.data_dir,
                )
                if not await mark():
                    return "denied", None
                sent = True
                result = await registry.call_untruncated(
                    p["tool"], p["args"], internal_call_id=call.id
                )
                if result.outcome != ToolOutcome.succeeded:
                    return "unknown", None
                output = result.output
                limit = registry.spec(p["tool"]).model_result_chars
            else:
                server, grant, headers = mcp_tools.current_grant(settings, offer.server)
                client = McpHttpClient()
                listing, session = await client.open_session(
                    server.endpoint, headers=headers, timeout=5
                )
                mcp_tools.validate_session(listing, grant, p["args"])
                _, current, live_headers = mcp_tools.current_grant(settings, offer.server)
                if (
                    live_headers != headers
                    or not check_tool_execution_policy(
                        current, channel=offer.server["channel"], confirmed=True
                    ).allowed
                    or not await mark()
                ):
                    return "denied", None
                if session:
                    headers["Mcp-Session-Id"] = session
                sent = True
                reply = await client.call_tool(
                    server.endpoint, grant.name, p["args"], headers=headers, timeout=8
                )
                if reply.is_error:
                    return "failed", None
                output = reply.text
                limit = 1600
        return "succeeded", {
            "data": output[:limit],
            "truncated": len(output) > limit,
            "untrusted": True,
            "observed_at": utcnow().isoformat(),
        }
    except Exception:
        # An interrupted exchange after dispatch cannot prove non-execution.
        return ("unknown" if sent else "failed"), None
