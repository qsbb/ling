"""Authorize the exact inputs of a late model response before each delivery."""

from __future__ import annotations

from collections.abc import Collection

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from ling.domains.conversation.context_sources import context_sources_available
from ling.domains.memory.experience import (
    CURRENT_FACT_PREFIX,
    LOCAL_LOOKUP,
    fact_projections_current,
    local_lookups_current,
)
from ling.domains.memory.gist_store import projections_current as gists_current
from ling.domains.memory.gist_store import uses_projection as uses_gist
from ling.infra.models import Message, Window
from ling.kernel.group_history import verified_history
from ling.kernel.handoff import HandoffService
from ling.kernel.living_effects import ORIGIN_PREFIX, SHARE_PREFIX
from ling.kernel.relationship_setting import PREFIX, background
from ling.kernel.self_account import (
    ACTION_PREFIX,
    SPEECH_PREFIX,
    actions_current,
    speech_current,
)
from ling.ports.channel import ChannelConnector
from ling.settings.service import published_memory_policy


def uses_projection(sources: Collection[str]) -> bool:
    return uses_gist(sources) or any(
        ref.startswith(("awareness:", "private_core:", "private_rule:", "private_view:", "group_rule:", "group_view:", "group_word:", "group_advice:", "shared:", "archive:", "private_scope:", "handoff:", "video_review:", CURRENT_FACT_PREFIX, LOCAL_LOOKUP,
                        PREFIX, SPEECH_PREFIX, SHARE_PREFIX, ACTION_PREFIX))
        for ref in sources
    )


def needs_recheck(sources: Collection[str]) -> bool:
    """History can retain dependencies without replaying a one-delivery projection."""
    return uses_projection(sources) or any(ref.startswith(ORIGIN_PREFIX) for ref in sources)


async def projections_current(
    session: AsyncSession, *, sources: Collection[str], subject_id: str, window_id: str,
    group_sources: frozenset[str] | None = None,
) -> bool:
    advice = {ref for ref in sources if ref.startswith("group_advice:")}
    if advice:
        from ling.domains.group_context import advice_ref

        current_window = await session.get(Window, window_id, populate_existing=True)
        if (not current_window or current_window.visibility != "group_scope"
                or advice != {await advice_ref(session, current_window)}):
            return False
    required = {ref.removeprefix("shared:") for ref in sources if ref.startswith("shared:")}
    if required and not required.issubset(group_sources or ()):
        return False
    if group_sources:
        from ling.domains.audience import AudienceSnapshot

        snapshot = await AudienceSnapshot.freeze(
            session, subject_id=subject_id, window_id=window_id,
            window_visibility="group_scope", whole_group_source_ids=group_sources,
        )
        group_sources = snapshot.whole_group_source_ids if snapshot.allows_long_term_memory() else frozenset()
        if required and not required.issubset(group_sources):
            return False
    rules = {ref for ref in sources if ref.startswith("group_rule:")}
    if rules:
        from ling.domains.relationship.preferences import previous_group_preferences

        current_window = await session.get(Window, window_id, populate_existing=True)
        if not group_sources or not current_window:
            return False
        current_rules = await previous_group_preferences(
            session, actor_id=current_window.actor_id, subject_id=subject_id, origins=snapshot.group_origins,
        )
        if not rules.issubset({key for _, key in current_rules}):
            return False
    perspectives = {ref for ref in sources if ref.startswith("group_view:")}
    if perspectives:
        from ling.kernel.relationship_review import prior_group_views, prior_view_ref

        target = await session.get(Window, window_id, populate_existing=True)
        if not group_sources or not target:
            return False
        views = await prior_group_views(
            session, window=target, subject_id=subject_id, policy=await published_memory_policy(session),
            origins=snapshot.group_origins,
        )
        if not perspectives.issubset({prior_view_ref(view) for view in views}):
            return False
    words = {ref for ref in sources if ref.startswith("group_word:")}
    if words:
        from ling.domains.memory.group_jargon import learned_current

        if not group_sources or not await learned_current(session, window_id, words, group_sources):
            return False
    facts_in_view = {ref for ref in sources if ref.startswith("awareness:")}
    if facts_in_view:
        from ling.domains.awareness.service import AwarenessService

        if group_sources is not None:
            return False
        items = await AwarenessService(session).visible_for_window(
            subject_id=subject_id, window_id=window_id, window_visibility="subject_private",
        )
        if not facts_in_view.issubset({item.receipt for item in items if item.receipt}):
            return False
    core = {ref for ref in sources if ref.startswith("private_core:")}
    if core:
        from ling.domains.memory.core import CoreMemoryService
        from ling.domains.private_continuity import limits

        access = await limits(session, subject_id, window_id)
        if group_sources is not None or not access or not access.endpoint_stamp:
            return False
        valid_pins: set[str] = set()
        await CoreMemoryService(session, policy=await published_memory_policy(session)).render(
            subject_id=subject_id, access=access, receipts=valid_pins,
        )
        if not core.issubset(valid_pins):
            return False
    local_rules = {ref for ref in sources if ref.startswith("private_rule:")}
    local_views = {ref for ref in sources if ref.startswith("private_view:")}
    if local_rules or local_views:
        from ling.domains.private_continuity import limits
        from ling.domains.relationship.continuity import (
            latest_understanding_event,
            understanding_ref,
        )
        from ling.domains.relationship.preferences import local_preferences

        dest = await session.get(Window, window_id, populate_existing=True)
        local_access = await limits(session, subject_id, window_id)
        if (group_sources is not None or not dest or dest.archived
                or not local_access or not local_access.endpoint_stamp):
            return False
        if local_rules and not local_rules.issubset({
            ref for _, ref in await local_preferences(session, dest, subject_id, local_access.endpoint_stamp)
        }):
            return False
        if local_views:
            latest = await latest_understanding_event(
                session, subject_id=subject_id, window=dest, source_available=context_sources_available,
            )
            if not latest or local_views != {understanding_ref(dest, latest, local_access.endpoint_stamp)}:
                return False
    private_refs = {ref for ref in sources if ref.startswith("private_scope:")}
    if private_refs:
        from ling.domains.private_continuity import limits

        scope = await limits(session, subject_id, window_id)
        if group_sources is not None or scope is None or private_refs != {scope.receipt}:
            return False
    local = {ref for ref in sources if ref.startswith(LOCAL_LOOKUP)}
    if local and not await local_lookups_current(
        session, sources=local, subject_id=subject_id, window_id=window_id,
        group_sources=group_sources, policy=await published_memory_policy(session),
    ):
        return False
    video = any(ref.startswith("video_review:") for ref in sources)
    if video:
        from ling.kernel.video_review import current

        if group_sources is not None or not await current(
            session, sources=sources, subject=subject_id, window_id=window_id,
        ):
            return False
    archives = {ref for ref in sources if ref.startswith("archive:")}
    if archives:
        from ling.domains.memory.archive_gists import current_sources

        if group_sources is not None or not await current_sources(
            session, subject_id, window_id, archives, await published_memory_policy(session),
        ):
            return False
    actions = any(ref.startswith(ACTION_PREFIX) for ref in sources)
    if actions and (group_sources is not None or not await actions_current(
        session, sources=sources, subject_id=subject_id, window_id=window_id,
    )):
        return False
    speech = any(ref.startswith((SPEECH_PREFIX, SHARE_PREFIX, ORIGIN_PREFIX)) for ref in sources)
    if speech and (group_sources is not None or not await speech_current(
        session, sources=sources, subject_id=subject_id, window_id=window_id,
    )):
        return False
    authored = {ref for ref in sources if ref.startswith(PREFIX)}
    if authored:
        target = await session.get(Window, window_id, populate_existing=True)
        if target is None:
            return False
        setting = await background(
            session, actor_id=target.actor_id, window_id=window_id, subject_id=subject_id,
            group=target.visibility == "group_scope",
        )
        if not setting or authored != {setting.source}:
            return False
    handoffs = [ref for ref in sources if ref.startswith("handoff:")]
    if handoffs:
        target = await session.get(Window, window_id, populate_existing=True)
        if target is None:
            return False
        service = HandoffService(session, actor_id=target.actor_id)
        for ref in handoffs:
            if not await service.authorized(ref, subject_id=subject_id, current_window_id=window_id):
                return False
    facts = any(ref.startswith(CURRENT_FACT_PREFIX) for ref in sources)
    if facts and (
        group_sources is not None or not await fact_projections_current(
            session, sources=sources, subject_id=subject_id, window_id=window_id,
            policy=await published_memory_policy(session),
        )
    ):
        return False
    if not uses_gist(sources):
        return bool(advice or required or authored or handoffs or archives or local or private_refs
                    or core or local_rules or local_views or facts_in_view or facts or speech or actions or video)
    return await gists_current(
        session, sources=sources, subject_id=subject_id, window_id=window_id, group_sources=group_sources,
    )


async def pending_sources_current(
    session: AsyncSession, window_id: str, message_id: str, subject_id: str,
    sources: tuple[str, ...], connector: ChannelConnector | None,
) -> bool:
    window = await session.get(Window, window_id, populate_existing=True)
    if window is None or window.archived or window.contact_unavailable:
        return False
    group = window.visibility == "group_scope"
    if not group and window.subject_id != subject_id:
        return False
    shared = None
    if group:
        if connector is None:
            return False
        access = await verified_history(
            session, window=window, window_ref=window.platform_reference,
            connector=connector, policy=await published_memory_policy(session),
        )
        shared = access.source_ids if access else frozenset()
    checked = tuple(ref for ref in sources if needs_recheck((ref,)))
    if checked and not await projections_current(
        session, sources=sources, subject_id=subject_id, window_id=window.id, group_sources=shared,
    ):
        return False
    # The exact lookup or cross-window grant still belongs to this one
    # response. Everything else must also remain available on its own terms.
    return bool(await session.scalar(select(Message.id).where(
        Message.id == message_id, Message.window_id == window_id,
        context_sources_available(
            Message, group_sources=shared or (), delivery_projections=checked,
            speech_origins={ref for ref in checked if ref.startswith((ORIGIN_PREFIX, SHARE_PREFIX))},
        ),
    )))
