"""Owner-provided background for one explicitly identified public group."""

from sqlalchemy.ext.asyncio import AsyncSession

from ling.domains.group_audience import group_address as address
from ling.infra.group_jargon import GroupWindowAdvice
from ling.infra.models import Window


async def read_advice(db: AsyncSession, window: Window) -> GroupWindowAdvice | None:
    key = address(window)
    if key:
        row = await db.get(GroupWindowAdvice, window.id, populate_existing=True)
        if row and key == (row.actor_id, row.scope, row.instance_id, row.group_ref):
            return row
    return None
