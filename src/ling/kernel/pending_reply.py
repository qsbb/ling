"""Authorize the exact inputs of a late model response before each delivery."""

from __future__ import annotations

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from ling.domains.conversation.context_sources import context_sources_available
from ling.domains.memory.gist_store import projections_current, uses_projection
from ling.infra.models import Message, Window
from ling.kernel.group_history import verified_history
from ling.ports.channel import ChannelConnector
from ling.settings.service import published_memory_policy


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
    checked = tuple(ref for ref in sources if uses_projection((ref,)))
    if checked and not await projections_current(
        session, sources=sources, subject_id=subject_id, window_id=window.id, group_sources=shared,
    ):
        return False
    # The exact lookup or cross-window grant still belongs to this one
    # response. Everything else must also remain available on its own terms.
    return bool(await session.scalar(select(Message.id).where(
        Message.id == message_id, Message.window_id == window_id,
        context_sources_available(Message, group_sources=shared or (), delivery_projections=checked),
    )))
