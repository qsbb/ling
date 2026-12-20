"""Remove the subject's projected facts tied to this source."""

from sqlalchemy import cast, delete
from sqlalchemy.dialects.postgresql import JSONB, array
from sqlalchemy.ext.asyncio import AsyncSession

from ling.infra.models import AwarenessItemRow


async def remove_facts(session: AsyncSession, *, subject_id: str, refs: tuple[str, ...]) -> None:
    await session.execute(delete(AwarenessItemRow).where(
        AwarenessItemRow.subject_id == subject_id,
        cast(AwarenessItemRow.source_event_ids, JSONB).has_any(array(refs)),
    ))
