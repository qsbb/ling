"""Background offers are fresh, private and approved per call. Chat grants are never replayed."""

from __future__ import annotations

import asyncio
import json
from collections import Counter
from dataclasses import dataclass
from urllib.parse import urlsplit

from ling.capabilities.mcp_client import (
    MCP_SERVERS_FILENAME,
    McpHttpClient,
    McpServerStore,
)
from ling.capabilities.tool_plugins import ToolPlugin, load_tool_plugins, register_tool_plugin
from ling.capabilities.tools import ToolOutcome, ToolRegistry
from ling.domains.work.service import (
    UNKNOWN,
    attempts,
    digest,
    ensure,
    origin_current,
    policy,
    request_sources,
)
from ling.infra.models import Window, WorkAttempt, utcnow
from ling.kernel import mcp_execution, tool_discovery
from ling.kernel.work import external
from ling.ports.model import ToolDefinition

_MENU_CHARS = 16_000
_MENU_COUNT = 24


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


def configured(settings, enabled, scope, *, only: str | None = None):
    if "http" in enabled:
        try:
            plugins = load_tool_plugins(settings.data_dir)
        except ValueError:
            plugins = ()
        for plugin in plugins:
            if not plugin.enabled or not plugin.model_callable or (only and plugin.tool_id != only):
                continue
            registry = ToolRegistry()
            register_tool_plugin(registry, plugin, text="", natural=True)
            spec = registry.spec(plugin.tool_id)
            if spec is None:
                continue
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
            for server, grant, schema, name in mcp_execution.catalogue(store, only=only):
                dest = destination(server.endpoint)
                if grant.input_schema is None or not dest:
                    continue
                proof = {
                    "server": server.id,
                    "channel": scope["channel"],
                    "name": grant.name,
                    "fingerprint": mcp_execution.grant_fingerprint(server, grant),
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


async def offers(db, w, settings, *, only: str | None = None):
    if not w.window_id or not w.subject_id or w.source["kind"] not in {"chat", "owner"}:
        return []
    rev, options = await policy(db, w.actor_id)
    if not options.enabled or not options.background_tools:
        return []
    scope = await external.scope(db, w)
    if scope is None:
        return []
    window = await db.get(Window, w.window_id)
    scope.update(policy=rev, channel=window.channel)
    # Apply aggregate bounds to the page, not to the searchable and re-bindable catalogue.
    enabled = options.background_tools

    def read():
        result = list(configured(settings, enabled, scope, only=only))
        counts = Counter(o.card["id"] for o in result)
        return [o for o in result if counts[o.card["id"]] == 1
                and len(json.dumps(o.card, ensure_ascii=False)) <= _MENU_CHARS]

    return await asyncio.to_thread(read)


async def menu(db, w, settings):
    cards = [o.card for o in await offers(db, w, settings)]
    if len(cards) <= _MENU_COUNT and sum(len(json.dumps(c, ensure_ascii=False)) for c in cards) <= _MENU_CHARS:
        return cards, None
    # An identical success is already available as a receipt and cannot be
    # resubmitted. Do not keep suggesting it solely because the goal is unchanged.
    # A fresh search can still select this tool, for example with a different input.
    open_tool = None
    if call_id := (w.progress.get("observation") or {}).get("tool_attempt"):
        prior = await db.get(WorkAttempt, call_id)
        if (prior and prior.work_id == w.id and prior.revision == w.revision
                and prior.runner == "tool" and prior.state == "succeeded"):
            open_tool = prior.package.get("tool")
    return await asyncio.to_thread(
        _page, cards, [w.id, w.epoch, w.revision, w.window_id, w.subject_id],
        f"{w.objective} {w.requirements or ''}", w.progress.get("tool_page"), open_tool,
    )


def _page(cards, identity, goal, saved, open_tool):
    scope = digest([*identity, sorted((c["id"], c["version"]) for c in cards)])
    index = tool_discovery.Directory(
        [ToolDefinition(c["id"], c["purpose"], c["schema"]) for c in cards],
        scope=scope, max_entries=_MENU_COUNT - 1,
    )
    last = index.restore(saved)
    view = index.project(
        goal, selected=last.matches if last else (),
        browse_on_miss=bool(last and last.status == "no_match"),
    )
    lookup = {
        "id": index.lookup.name, "version": index.revision,
        "purpose": index.lookup.description, "schema": index.lookup.parameters,
        **({"last": last.result()} if last else {}),
    }
    by_name = {c["id"]: c for c in cards}
    visible = []
    size = len(json.dumps(lookup, ensure_ascii=False))
    for tool in view:
        if tool.name == index.lookup.name or (
            tool.name == open_tool and not (last and tool.name in last.matches)
        ):
            continue
        item = by_name[tool.name]
        length = len(json.dumps(item, ensure_ascii=False))
        if length + size <= _MENU_CHARS:
            visible.append(item)
            size += length
    return [*visible, lookup], index


def from_request(w, args, schema):
    return len(json.dumps(args)) <= 4096 and any(
        mcp_execution.from_source(args, text, schema) for text in request_sources(w)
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
    ensure(await origin_current(db, w), "委托人原文已不可用")
    ensure(from_request(w, args, item["schema"]), "参数只能取自委托人提供的原文")
    key = digest([item["kind"], item["id"], args])
    for other in await attempts(db, w):
        if other.runner == "tool" and other.package.get("effect") == key:
            ensure(other.state not in UNKNOWN, "上次执行结果未知，不能重复外送")
            ensure(other.revision != w.revision or other.state != "succeeded", "已有本次调用结果")
    return key


async def binding(db, w, a, settings):
    p = a.package
    if not p.get("effect") or p.get("request") != signature(a) or not await origin_current(db, w):
        return None
    # History rereads validate this exact definition. Avoid rebuilding every
    # unrelated schema for every receipt in the same history.
    for offer in await offers(db, w, settings, only=p["tool"]):
        if (
            offer.card["id"] == p["tool"]
            and digest(offer.card) == p["definition"]
            and from_request(w, p["args"], offer.card["schema"])
        ):
            return offer
    return None


async def execute(settings, call, offer, mark):
    """Only the work transaction can approve the exact attempt and commit its send marker."""
    p = call.package
    if offer.server:
        async def authorize(_schema: dict) -> bool:
            # mark() rebinds the offer, material, revision and work permit.
            return await mark()

        exchange = mcp_execution.McpExchange()
        await exchange.run(
            settings, offer.server, p["args"], client=McpHttpClient(), confirmed=True,
            timeout=18, authorize=authorize,
        )
        if exchange.state != "succeeded":
            return exchange.state, None
        # Only the persistent work observation uses this excerpt. Chat pages
        # the original receipt in memory without dispatching a second call.
        output = exchange.text[:1600]
        truncated = exchange.truncated or len(output) < len(exchange.text)
    else:
        sent = False
        try:
            async with asyncio.timeout(18):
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
                limit = registry.spec(p["tool"]).model_result_chars
                output, truncated = result.output[:limit], len(result.output) > limit
        except Exception:
            # An interrupted exchange after dispatch cannot prove non-execution.
            return ("unknown" if sent else "failed"), None
    return "succeeded", {
        "data": output,
        "truncated": truncated,
        "untrusted": True,
        "observed_at": utcnow().isoformat(),
    }
