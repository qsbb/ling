"""Explain the static conditions of an ordinary turn, without projecting or running it."""

from __future__ import annotations

from dataclasses import dataclass
from datetime import UTC, datetime
from typing import Literal

from sqlalchemy import String, and_, cast, func, or_, select
from sqlalchemy.ext.asyncio import AsyncSession

from ling.capabilities.tools import ToolRegistry
from ling.capabilities.web_search import search_sources
from ling.domains.audience import AudienceSnapshot
from ling.infra.models import ConnectorInstance, DeferredReply, Operation, Turn, Window
from ling.infra.onebot_identity import account_digest
from ling.infra.platform_window import split_window_ref
from ling.kernel import channel_actions
from ling.kernel.connector_runtime import ConnectorRuntime
from ling.kernel.tool_view import EmergencyStopRegistry
from ling.ports import tool_ids as ids
from ling.ports.config import EffectiveConfig
from ling.ports.model import kind_may_have_native_tools, profile_supports_native_tools


@dataclass(frozen=True)
class Capability:
    id: str
    state: Literal["candidate", "conditional", "blocked", "unknown"]
    reasons: tuple[str, ...] = ()


@dataclass(frozen=True)
class Pending:
    delivery_uncertain: int
    delivery_expired: int
    turn_checking: int
    action_receipts: int
    action_confirmation: int


@dataclass(frozen=True)
class WindowAssembly:
    checked_at: datetime
    capabilities: list[Capability]
    pending: Pending


async def _pending(session: AsyncSession, window: Window) -> Pending:
    # Require a stable window link. A reused title, peer or namespace is insufficient.
    data = Operation.payload
    turns = select(Turn.id).where(Turn.window_id == window.id)
    plans = select("plan_" + Turn.id).where(Turn.window_id == window.id)
    ids_in_payload = [data[k].as_string() for k in ("manual_window_id", "reply_window_id", "target_window_id")]
    delivery = and_(
        Operation.kind == "delivery", Operation.state == "uncertain",
        data["channel"].as_string() == window.channel, data["window_ref"].as_string() == window.platform_reference,
        *(or_(key.is_(None), key == window.id) for key in ids_in_payload),
        or_(*(key == window.id for key in ids_in_payload),
            data["reply_plan"].as_string().in_(plans), data["group_turn_id"].as_string().in_(turns)),
    )
    if window.channel == "onebot":
        instance = data["target_instance_id"].as_string()
        account = data["onebot_account"].as_string()
        if window.trusted_instance_key:
            delivery = and_(delivery, instance == window.trusted_instance_key[1])
        else:
            delivery = and_(delivery, instance.is_(None))
        if window.platform_account_ref:
            delivery = and_(delivery, or_(account.is_(None), account == account_digest(window.platform_account_ref)))
    expired = data["reconcile_expired"].as_string()
    checking = and_(
        data["reply_window_id"].as_string() == window.id,
        select(Turn.id).where(
            Turn.window_id == window.id, Turn.id == data["turn_id"].as_string(),
            cast(Turn.attempt, String) == data["reply_attempt"].as_string(),
        ).exists(),
        or_(
            and_(Operation.kind == "turn.checking", Operation.state == "proposed"),
            and_(Operation.kind == "delivery.pending", Operation.state.in_(("proposed", "running")),
                 data["reason"].as_string() == "turn_checking"),
        ),
    )
    action = and_(Operation.kind == channel_actions.KIND, data["source"].as_string() == window.id)
    # Count operations, never their individual receipts. Do not load arguments or result text.
    unresolved, ended, markers, receipts, approvals = (await session.execute(select(
        func.count().filter(delivery, expired.is_distinct_from("true")),
        func.count().filter(delivery, expired == "true"),
        func.count().filter(checking),
        func.count().filter(action, Operation.state.in_(("unknown", "submitted", "dispatching"))),
        func.count().filter(action, Operation.state.in_((channel_actions.WAIT, "waiting_human"))),
    ).where(
        Operation.actor_id == window.actor_id, Operation.subject_id == window.subject_id,
        Operation.kind.in_(("delivery", "turn.checking", "delivery.pending", channel_actions.KIND)),
        Operation.state.in_(("uncertain", "proposed", "running", *channel_actions.ACTIVE_APPLY)),
    ))).one()
    deferred = await session.scalar(select(func.count()).select_from(DeferredReply).where(
        DeferredReply.actor_id == window.actor_id, DeferredReply.subject_id == window.subject_id,
        DeferredReply.window_id == window.id, DeferredReply.state.in_(("claimed", "uncertain")),
        DeferredReply.reason.in_(("turn_checking", "turn_dispatching")),
    ))
    return Pending(unresolved, ended, markers + (deferred or 0), receipts, approvals)


def _tool_limits(
    window: Window, config: EffectiveConfig, stopped: dict[str, datetime] | None,
) -> tuple[str, ...]:
    reasons = []
    if window.archived:
        reasons.append("archived")
    if stopped is None:
        reasons.append("stop_unreadable")
    elif "global" in stopped:
        reasons.append("global_stop")
    elif window.id in stopped:
        reasons.append("window_stop")
    if not config.dialogue.tools_enabled:
        reasons.append("tools_disabled")
    profile = "dialogue.fast"
    route = config.resolve_profile(profile)
    if not route.enabled or not route.usable:
        reasons.append("model_unavailable" if route.enabled else "model_disabled")
    else:
        binding = config.routing_binding(profile)
        providers = [route.provider_id]
        if binding and config.can_fallback(binding):
            providers.append(binding.fallback_provider_id)
        if not profile_supports_native_tools(profile) or not any(
            kind_may_have_native_tools(config.providers[key].kind) for key in providers if key and key in config.providers
        ):
            reasons.append("tool_protocol_unavailable")
    return tuple(reasons)


def _query(
    key: str, window: Window, config: EffectiveConfig, audience: AudienceSnapshot, *,
    tools: ToolRegistry | None, limits: tuple[str, ...], search_configured: bool,
) -> Capability:
    blockers = list(limits)
    condition = None
    if not tools or tools.builtin_binding(key) in {"missing", "conflict"}:
        blockers.append("registration_error")
    elif (spec := tools.spec(key)) and not spec.model_callable:
        blockers.append("not_model_callable")
    if key == ids.WEB_SEARCH_TOOL_ID:
        if window.external_tools_paused:
            blockers.append("external_paused")
        if audience.is_group:
            blockers.append("group_scope")
        if not audience.allows_long_term_memory():
            blockers.append("sealed")
        if config.dialogue.tools_enabled and not search_configured:
            blockers.append("no_search_source")
        condition = "first_request"
    elif key == ids.MEDIA_WATCH_VIDEO_TOOL_ID:
        video = config.resolve_profile("perception.video")
        if not video.enabled or not video.usable:
            blockers.append("video_unavailable")
        condition = "video_reference"
    elif key in {
        ids.KNOWLEDGE_SEARCH_TOOL_ID, ids.MEMORY_CURRENT_FACT_TOOL_ID, ids.MEMORY_SHARED_ARRANGEMENT_TOOL_ID,
        ids.MEMORY_EXPERIENCE_TOOL_ID, ids.MEMORY_SOURCE_TOOL_ID,
    }:
        if not audience.allows_long_term_memory():
            blockers.append("sealed")
        if key != ids.KNOWLEDGE_SEARCH_TOOL_ID and config.memory.max_injected_memories <= 0:
            blockers.append("memory_disabled")
        if key == ids.MEMORY_SHARED_ARRANGEMENT_TOOL_ID:
            if config.memory.shared_events != "enabled":
                blockers.append("shared_events_disabled")
            condition = "shared_sources"
        elif key == ids.MEMORY_EXPERIENCE_TOOL_ID:
            condition = "memory_request"
        elif key == ids.MEMORY_SOURCE_TOOL_ID:
            if config.memory.records_on_request:
                blockers.append("records_on_request")
            condition = "memory_reference"
    elif key != ids.CLOCK_NOW_TOOL_ID:
        return Capability(key, "unknown", ("conditions_unknown",))
    if blockers:
        return Capability(key, "blocked", tuple(blockers))
    return Capability(key, "conditional", (condition,)) if condition else Capability(key, "candidate")


async def _channel(
    session: AsyncSession, window: Window, *, runtime: ConnectorRuntime | None, external_enabled: bool,
) -> Capability:
    key = "platform.reply"
    if window.archived or window.contact_unavailable:
        return Capability(key, "blocked", ("archived" if window.archived else "contact_unavailable",))
    if window.channel == "web":
        return Capability(key, "candidate")
    if not external_enabled:
        return Capability(key, "blocked", ("connectors_disabled",))
    origin = window.trusted_instance_key
    if not origin:
        return Capability(key, "unknown", ("origin_unknown",))
    enabled = await session.scalar(select(ConnectorInstance.enabled).where(
        ConnectorInstance.scope == origin[0], ConnectorInstance.instance_id == origin[1],
        ConnectorInstance.deleted_at.is_(None),
    ))
    if not enabled:
        return Capability(key, "blocked", ("instance_disabled",))
    state = runtime.local_state(*origin) if runtime else "unobserved"
    if state == "disabled":
        return Capability(key, "blocked", ("instance_disabled",))
    if not runtime or state != "attached":
        return Capability(key, "unknown", ("connector_unobserved",))
    connector = runtime.connector(*origin)
    parts = split_window_ref(window.platform_reference)
    account = getattr(connector, "configured_account_id", None)
    if not parts or not account or not window.platform_account_ref:
        return Capability(key, "unknown", ("account_unverified",))
    if (getattr(connector, "login_account_mismatch", False) is True
            or getattr(connector, "connector_id", None) != window.channel
            or str(account) != window.platform_account_ref or getattr(connector, "instance_id", None) != parts[0]
            or getattr(connector, "_ling_instance_key", None) != origin):
        return Capability(key, "blocked", ("binding_changed",))
    return Capability(key, "conditional", ("platform_recheck",))


async def _actions(
    session: AsyncSession, window: Window, *, runtime: ConnectorRuntime | None, external_enabled: bool,
    limits: tuple[str, ...], audience: AudienceSnapshot, stopped: dict[str, datetime] | None, reply: Capability,
) -> Capability:
    key = "platform.actions"
    if limits:
        return Capability(key, "blocked", limits)
    if not audience.allows_long_term_memory():
        return Capability(key, "blocked", ("sealed",))
    grant = channel_actions.grant_data(window)
    if not grant.get("tools"):
        return Capability(key, "blocked", ("no_grant",))
    target_id = grant.get("target_window_id")
    if not isinstance(target_id, str):
        return Capability(key, "blocked", ("binding_changed",))
    target = window if target_id == window.id else await session.scalar(select(Window).where(
        Window.id == target_id, Window.subject_id == window.subject_id, Window.actor_id == window.actor_id,
        Window.historical_parent_id.is_(None), Window.recovery_owner_subject_id.is_(None),
    ))
    if (not target or not channel_actions.origin_allowed(window, target)
            or grant.get("binding") != channel_actions.binding(target)):
        return Capability(key, "blocked", ("binding_changed",))
    if stopped and target.id in stopped:
        return Capability(key, "blocked", ("target_stop",))
    channel = reply if target is window else await _channel(
        session, target, runtime=runtime, external_enabled=external_enabled,
    )
    return Capability(key, channel.state, channel.reasons)


async def read_window_assembly(
    session: AsyncSession, window: Window, *, config: EffectiveConfig, tools: ToolRegistry | None,
    runtime: ConnectorRuntime | None, external_enabled: bool, stops: EmergencyStopRegistry, search_key: str,
) -> WindowAssembly:
    now = datetime.now(UTC)
    audience = await AudienceSnapshot.freeze(
        session, subject_id=window.subject_id, window_id=window.id, window_visibility=window.visibility,
    )
    config = config.for_window(window)
    stopped = stops.snapshot()
    limits = _tool_limits(window, config, stopped)
    search_configured = bool(search_sources(config.dialogue, search_key))
    capabilities = [
        _query(key, window, config, audience, tools=tools, limits=limits, search_configured=search_configured)
        for key in ids.BUILTIN_QUERY_IDS
    ]
    reply = await _channel(session, window, runtime=runtime, external_enabled=external_enabled)
    actions = await _actions(
        session, window, runtime=runtime, external_enabled=external_enabled, limits=limits,
        audience=audience, stopped=stopped, reply=reply,
    )
    if audience.is_group and not config.dialogue.group_reply_delivery_enabled:
        reply = Capability(reply.id, "blocked", ("group_delivery_disabled",))
    capabilities.extend((reply, actions))
    return WindowAssembly(now, capabilities, await _pending(session, window))
