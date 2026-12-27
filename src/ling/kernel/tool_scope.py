"""Recheck the original conversation immediately before an external request."""

from contextlib import suppress

from sqlalchemy.ext.asyncio import AsyncSession

from ling.domains.awareness.service import AwarenessService, IsolationMode
from ling.infra.models import Window
from ling.kernel.visibility import is_group_visibility
from ling.settings.service import published_dialogue_policy


async def external_allowed(
    db: AsyncSession,
    *,
    actor: str,
    window_id: str,
    subject: str,
    revision: int,
    privacy_revision: int | None = None,
) -> bool:
    row = await db.get(Window, window_id, populate_existing=True)
    if (
        row is None
        or row.actor_id != actor
        or row.subject_id != subject
        or row.archived
        or row.recovery_owner_subject_id
        or is_group_visibility(row.visibility)
        or row.external_tools_paused
        or row.external_tools_revision != revision
    ):
        return False
    policy = await AwarenessService(db).policy(subject)
    if policy.mode is IsolationMode.sealed or (
        privacy_revision is not None and policy.revision != privacy_revision
    ):
        return False
    return (await published_dialogue_policy(db)).tools_enabled


async def withdrawn_tools(
    *,
    settings,
    source_id: str,
    subject: str,
    turn_id: str,
    text: str,
    attempt: int,
    external_revision: int,
    privacy_revision: int,
    initiative: bool,
    resolve,
    original,
    channel_ids: set[str],
    device_ids: set[str],
    external_ids: set[str],
) -> set[str]:
    """Reproject only sources present at turn start. A reinstallation never replaces a handler in place."""
    from ling.capabilities.external_plugins_wiring import load_external_tools
    from ling.capabilities.tool_plugins import load_tool_plugins, register_tool_plugin
    from ling.capabilities.tools import ToolRegistry, ToolSpec
    from ling.infra.db import independent_session_scope
    from ling.kernel import channel_actions, mcp_tools
    from ling.universal import dialogue as devices

    active: dict[str, ToolSpec | None] = {}
    watched = channel_ids | device_ids | external_ids
    try:
        async with independent_session_scope() as db:
            source = await db.get(Window, source_id)
            if (
                not source
                or source.actor_id != settings.actor_id
                or source.archived
                or not (await published_dialogue_policy(db)).tools_enabled
            ):
                return watched
            external = bool(external_ids or device_ids) and await external_allowed(
                db,
                actor=settings.actor_id,
                window_id=source_id,
                subject=subject,
                revision=external_revision,
                privacy_revision=privacy_revision,
            )
    except Exception:
        return watched
    if device_ids and external:
        try:
            async with independent_session_scope() as db:
                options = await devices.options(db, settings, source_id)
            projected = devices.project(settings, options, turn_id, attempt, text)
            active.update((spec.tool_id, spec) for spec, _ in projected)
        except Exception:
            pass  # An unavailable device directory does not revoke independent sources.
    if channel_ids:
        try:
            projected = await channel_actions.project_tools(
                settings=settings,
                source=source,
                subject=subject,
                origin="turn:" + turn_id,
                resolve=resolve,
                initiative=initiative,
            )
            active.update((spec.tool_id, spec) for spec, _ in projected)
        except Exception:
            pass  # Missing live authority removes this source, not the local dialogue.
    if external and external_ids:
        # Rebuild the source families independently, as on initial menu assembly.
        # Exceptions contribute no grants, and conflicting registrations match neither.
        candidates: list[ToolSpec] = []
        with suppress(Exception):
            candidates.extend(spec for spec, _ in await load_external_tools())
        if names := {name for name in external_ids if name.startswith("mcp_")}:
            with suppress(Exception):
                for name, revision in (await mcp_tools.current_bindings(settings, source, names)).items():
                    spec = original.spec(name)
                    if spec and spec.binding_revision == revision:
                        candidates.append(spec)
        try:
            plugins = ToolRegistry()
            for plugin in load_tool_plugins(settings.data_dir):
                if plugin.enabled and plugin.model_callable:
                    register_tool_plugin(
                        plugins, plugin, text=text, natural=True, data_dir=settings.data_dir
                    )
            candidates.extend(plugins.list_model_tools())
        except Exception:
            pass
        for item in candidates:
            active[item.tool_id] = None if item.tool_id in active else item
    missing = set()
    for name in watched:
        before, after = original.spec(name), active.get(name)
        # A device may have recorded a new last result since this very turn.
        if (
            name in device_ids
            and before
            and after
            and before.binding_revision == after.binding_revision
            and before.input_schema == after.input_schema
        ):
            continue
        if not before or before != after:
            missing.add(name)
    return missing
