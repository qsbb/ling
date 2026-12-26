"""Forget a stated preference and redact notes based on withdrawn evidence."""

from sqlalchemy import and_, cast, delete, or_, update
from sqlalchemy.dialects.postgresql import JSONB, array
from sqlalchemy.ext.asyncio import AsyncSession

from ling.domains.relationship.service import GROUP_REVIEWS, PERSONAL_REVIEWS
from ling.infra.models import RelationshipEvent, RelationshipPreference


async def remove_preference(session: AsyncSession, *, subject_id: str, message_id: str) -> None:
    await session.execute(delete(RelationshipPreference).where(
        RelationshipPreference.subject_id == subject_id, RelationshipPreference.source_message_id == message_id,
    ))


async def redact_notes(
    session: AsyncSession, *, subject_id: str, turn_id: str, refs: tuple[str, ...],
) -> None:
    # A view about someone else can still quote the withdrawn source.
    await session.execute(update(RelationshipEvent).where(
        or_(
            and_(RelationshipEvent.subject_id == subject_id, RelationshipEvent.turn_id == turn_id),
            and_(
                RelationshipEvent.kind.in_((*PERSONAL_REVIEWS, *GROUP_REVIEWS)),
                cast(RelationshipEvent.source_event_ids, JSONB).has_any(array(refs)),
            ),
        ),
    ).values(note=None))
