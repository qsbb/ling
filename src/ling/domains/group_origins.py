"""Qualify already attested originals against the current group, persona and source interval.

A group link alone is never evidence of visibility. Callers supply the live audience
assertion and never substitute an archive batch, a local message number or a name.
"""

from __future__ import annotations

from collections import defaultdict
from collections.abc import Collection

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from ling.domains.group_audience import group_binding
from ling.infra.group_identity import current_group, interval, same_route
from ling.infra.models import GroupIdentity, GroupSource, Message, Window


async def approved_origins(
    session: AsyncSession, window_id: str, source_ids: Collection[str],
) -> dict[str, frozenset[str]]:
    """Return only non-local originals. Never borrow the target's persona for a source."""
    if not source_ids:
        return {}
    target = await session.get(Window, window_id)
    if target is None or target.visibility != "group_scope":
        return {}
    group = await current_group(session, window_id)
    if not group:
        return {}
    candidates = await session.execute(
        select(Window, Message.id).select_from(GroupSource)
        .join(GroupIdentity, GroupIdentity.id == GroupSource.group_id)
        .join(Window, Window.id == GroupSource.window_id).join(Message, interval()).where(
            GroupSource.group_id == group.id, GroupSource.excluded.is_(False), GroupSource.evidence == "native",
            same_route(), Window.subject_id == target.subject_id, Window.id != window_id,
            Message.id.in_(source_ids), Message.state == "completed", Message.role.in_(("user", "actor")),
            Message.retracted_at.is_(None), Message.recalled_at.is_(None), Message.memory_hidden_at.is_(None),
            Message.recovery_record_only.is_(False),
        ).execution_options(populate_existing=True)
    )
    by_route: dict[str, set[str]] = defaultdict(set)
    routes: dict[str, Window] = {}
    for window, mid in candidates:
        routes[window.id] = window
        by_route[window.id].add(mid)
    if not routes or not (binding := await group_binding(session, target, None)):
        return {}
    result = {}
    for key, original in routes.items():
        if await group_binding(session, original, binding.persona_id, historical=True):
            result[key] = frozenset(by_route[key])
    return result


async def approved_windows(
    session: AsyncSession, window_id: str, source_ids: Collection[str],
) -> set[str]:
    return {window_id, *(await approved_origins(session, window_id, source_ids))}
