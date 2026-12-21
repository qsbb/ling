"""Owner-provided background for one explicitly identified public group."""

from sqlalchemy.ext.asyncio import AsyncSession

from ling.infra.group_jargon import GroupWindowAdvice
from ling.infra.models import Window


def address(window: Window) -> tuple[str, str, str, str] | None:
    if (window.archived or window.visibility != "group_scope" or window.channel not in {"onebot", "qqbot"}
            or window.origin_status != "known" or window.origin_scope != window.channel
            or not window.origin_instance_id or not window.connector_window_ref):
        return None
    return window.actor_id, window.channel, window.origin_instance_id, window.connector_window_ref


async def read_advice(db: AsyncSession, window: Window) -> GroupWindowAdvice | None:
    key = address(window)
    if key:
        row = await db.get(GroupWindowAdvice, window.id, populate_existing=True)
        if row and key == (row.actor_id, row.scope, row.instance_id, row.group_ref):
            return row
    return None
