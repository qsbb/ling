"""Read projections of the registries wired into the API. No discovery or execution."""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import Literal

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from ling.capabilities.platform_matrix import PLATFORM_MATRIX
from ling.capabilities.tools import MANUAL_TOOL_IDS, ToolRegistry
from ling.contracts.v1 import ModelRole
from ling.infra.models import DEFAULT_INSTANCE_ID, ConnectorInstance
from ling.kernel.connector_runtime import ConnectorRuntime
from ling.kernel.tool_view import EmergencyStopRegistry
from ling.ops.worker_progress import worker_progress
from ling.ports.config import EffectiveConfig
from ling.ports.model import PROFILE_CAPABILITIES
from ling.ports.model_routing import speech_registrations
from ling.ports.tool_ids import BUILTIN_QUERY_IDS, TOOL_IDS_BY_WIRE_NAME
from ling.settings.connector_fields import SCOPE_ACCESS, SCOPES
from ling.settings.service import RESERVED_PROFILES

DispatchManifest = Callable[[], dict[str, tuple[str, ...]]]


@dataclass(frozen=True)
class Issue:
    component: Literal["worker", "tool", "platform", "model"]
    id: str | None
    code: str


@dataclass(frozen=True)
class ProcessEvidence:
    id: str
    evidence: Literal["serving", "recent_poll", "unobserved"]
    observed_at: datetime | None
    queue_state: str | None = None


@dataclass(frozen=True)
class Topic:
    id: str
    sources: tuple[str, ...]
    consumer: str | None
    state: Literal["registered", "manual_only", "drain_only"]


@dataclass(frozen=True)
class Tool:
    id: str
    source: str
    binding: str
    state: str
    expected_processes: tuple[str, ...]


@dataclass(frozen=True)
class Platform:
    id: str
    sources: tuple[str, ...]
    binding: str
    state: str
    local_instances: int | None
    expected_processes: tuple[str, ...]


@dataclass(frozen=True)
class Role:
    id: str
    capability: str | None
    source: str
    state: str
    fell_back: bool
    expected_processes: tuple[str, ...]


@dataclass(frozen=True)
class Assembly:
    checked_at: datetime
    observation_minutes: int
    processes: list[ProcessEvidence]
    topics: list[Topic]
    tools: list[Tool]
    platforms: list[Platform]
    models: list[Role]
    issues: list[Issue]


def _topics(manifest: DispatchManifest | None, issues: list[Issue]) -> list[Topic]:
    if manifest is None:
        issues.append(Issue("worker", None, "missing_manifest"))
        return []
    try:
        # This is the same validation as at worker startup, in the API's copy of the code.
        rows = manifest()
    except ValueError:
        # Exception text can contain untrusted names. An invalid manifest is not a partial success.
        issues.append(Issue("worker", None, "invalid_dispatch"))
        return []
    result = []
    for key, sources in rows.items():
        if sources == ("manual",):
            result.append(Topic(key, sources, None, "manual_only"))
        else:
            consumer = "worker.media" if "media" in sources else "worker.main"
            result.append(Topic(key, sources, consumer, "drain_only" if "legacy" in sources else "registered"))
    return result


def _tools(
    registry: ToolRegistry | None, config: EffectiveConfig, stops: EmergencyStopRegistry,
    issues: list[Issue],
) -> list[Tool]:
    stopped = stops.snapshot()
    result = []
    queries = {item.tool_id: item for item in registry.query_assembly()} if registry else {}
    for key in (*BUILTIN_QUERY_IDS, *MANUAL_TOOL_IDS):
        manual = key in MANUAL_TOOL_IDS
        info = queries.get(key)
        binding = registry.builtin_binding(key) if registry else "missing"
        if not manual and (not info or TOOL_IDS_BY_WIRE_NAME.get(info.wire_name) != key):
            binding = "conflict" if info else "missing"
        if binding in {"missing", "conflict"}:
            issues.append(Issue("tool", key, "tool_" + binding))
            state = "unavailable"
        elif manual:
            state = "manual_only"
        elif stopped is None:
            state = "unknown"
        elif "global" in stopped:
            state = "stopped"
        elif not config.dialogue.tools_enabled or (info and info.registered and not info.model_callable):
            state = "disabled"
        else:
            state = "enabled"
        result.append(Tool(
            key, info.source if info else "manual" if manual else "default", binding, state,
            ("api",) if manual else ("api", "worker.main"),
        ))
    return result


async def _platforms(
    session: AsyncSession, runtime: ConnectorRuntime | None, external_enabled: bool, issues: list[Issue],
) -> list[Platform]:
    # A platform matrix entry or speech scene is not a promise to start a connector.
    bindings = runtime.registration_status() if runtime else {}
    try:
        speech = speech_registrations()
    except ValueError:
        issues.append(Issue("platform", None, "invalid_speech_registration"))
        speech = {}
    instances: dict[str, dict[str, bool]] = {}
    for scope, instance_id, enabled, deleted in await session.execute(select(
        ConnectorInstance.scope, ConnectorInstance.instance_id, ConnectorInstance.enabled, ConnectorInstance.deleted_at,
    ).where(ConnectorInstance.scope.in_(SCOPES))):
        instances.setdefault(scope, {})[instance_id] = enabled and deleted is None

    result = []
    for key in sorted(set(SCOPES) | PLATFORM_MATRIX.keys() | {scope for _, scope in speech}):
        scenes = [entry for (_, scope), entry in speech.items() if scope == key]
        sources = ["matrix"] if key in PLATFORM_MATRIX else []
        sources.extend(f"speech.{s.scene}" for s in scenes)
        local = None
        processes: tuple[str, ...] = ()
        if key in SCOPES:
            processes = ("api",)
            sources.append("connector")
            binding = bindings.get(key, "missing")
            if binding == "missing" or runtime is None:
                issues.append(Issue("platform", key, "missing_factory"))
                state = "unavailable"
            elif key == SCOPE_ACCESS:
                state = "settings_only"
            else:
                # Mirror the startup fallback for installations predating an instance directory.
                directory = instances.get(key, {})
                directory.setdefault(DEFAULT_INSTANCE_ID, True)
                states = [runtime.local_state(key, instance) for instance, enabled in directory.items() if enabled]
                local = states.count("attached")
                if not external_enabled or all(s == "disabled" for s in states):
                    state = "disabled"
                else:
                    state = "attached" if local else "unobserved"
        elif key == "web":
            processes = ("api",)
            binding, state = "native", "serving"
        else:
            binding = "declared"
            state = "pending" if scenes and all(s.pending for s in scenes) else "unobserved"
        result.append(Platform(key, tuple(sources), binding, state, local, processes))
    return result


def _models(config: EffectiveConfig, issues: list[Issue]) -> list[Role]:
    # Report the routing configuration used by both processes. Never construct a provider to inspect it.
    result = []
    for role in ModelRole:
        key = role.value
        capability = PROFILE_CAPABILITIES.get(key)
        if key in RESERVED_PROFILES:
            result.append(Role(key, capability, "reserved", "reserved", False, ()))
            continue
        if not capability:
            issues.append(Issue("model", key, "missing_capability"))
        resolved = config.resolve_profile(key)
        state = "disabled" if not resolved.enabled else "configured" if resolved.usable else "unavailable"
        result.append(Role(key, capability, resolved.source, state, resolved.fell_back, ("api", "worker")))
    return result


async def read_assembly(
    session: AsyncSession, *, config: EffectiveConfig, manifest: DispatchManifest | None,
    tools: ToolRegistry | None, runtime: ConnectorRuntime | None, external_enabled: bool,
    stops: EmergencyStopRegistry, observation_minutes: int,
) -> Assembly:
    now = datetime.now(UTC)
    issues: list[Issue] = []
    processes = [ProcessEvidence("api", "serving", now)]
    # The two consumers can share a process. Neither a queue row nor an API import proves a poll.
    for item in await worker_progress(session, now, warning_minutes=observation_minutes):
        if item["name"] not in {"worker_main", "worker_media"}:
            continue
        poll = item["last_poll_at"]
        processes.append(ProcessEvidence(
            item["name"].replace("_", "."), "recent_poll" if poll else "unobserved",
            datetime.fromisoformat(poll) if poll else None, item["state"],
        ))
    return Assembly(
        now, observation_minutes, processes, _topics(manifest, issues), _tools(tools, config, stops, issues),
        await _platforms(session, runtime, external_enabled, issues), _models(config, issues), issues,
    )
