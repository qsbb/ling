"""Withdraw pending outreach in source order, preserving the reason and delivery history."""

from collections.abc import Sequence

from sqlalchemy import Select, or_, update
from sqlalchemy.ext.asyncio import AsyncSession

from ling.infra.models import ProactiveOpportunity


async def reject_pending(
    session: AsyncSession, *, subject_id: str, intent_refs: Select[tuple[str]],
    memory_ids: Sequence[str], dependent_ids: Select[tuple[str]],
) -> None:
    pending = (
        ProactiveOpportunity.subject_id == subject_id,
        ProactiveOpportunity.state.in_(("candidate", "drafting", "bound_candidate")),
    )
    # A pending draft can reference both an intent and an assertion. Its first rejection wins.
    await session.execute(update(ProactiveOpportunity).where(
        *pending, ProactiveOpportunity.source_event_id.in_(intent_refs),
    ).values(state="rejected", reason="来源已遗忘", rejected_reason="来源已遗忘", draft_text=None))
    await session.execute(update(ProactiveOpportunity).where(
        *pending, or_(
            ProactiveOpportunity.related_memory_id.in_(memory_ids),
            ProactiveOpportunity.related_memory_id.in_(dependent_ids),
        ),
    ).values(state="rejected", rejected_reason="共同经历已不可用", draft_text=None))
