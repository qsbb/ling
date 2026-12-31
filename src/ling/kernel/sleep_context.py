"""Minimal sleep facts for audiences outside the private body panel."""

from datetime import datetime

from sqlalchemy.ext.asyncio import AsyncSession

from ling.domains.agenda.timeline import resolve_plan_timezone, resolve_zone
from ling.domains.persona.service import active_persona_id
from ling.domains.presence.sleep import recent, sessions


async def sleep_note(
    db: AsyncSession, actor: str, now: datetime, *, timezone: str | None = None, owner: bool = False
) -> str:
    """Only generic confirmed facts. No private observations, places or causes."""
    zone = resolve_zone(timezone or (await resolve_plan_timezone(db))[0])
    items = await sessions(db, actor, await active_persona_id(db), now, zone, detail=False)
    text = recent(items, now, zone)
    # No external cause in an ordinary chat. The body panel retains the actual source.
    return text if owner else text.replace("被叫醒了", "醒了")
