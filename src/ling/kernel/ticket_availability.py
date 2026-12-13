"""Read private scheduling context once, independently projecting ordinary dialogue evidence."""
import logging

from sqlalchemy.ext.asyncio import AsyncSession

from ling.domains.attention.availability import FREE, Availability, read_availability
from ling.domains.presence.service import PresenceService
from ling.kernel.calendar_lineage import CalendarLineage
from ling.settings.service import published_life_policy

logger = logging.getLogger(__name__)


async def current_ticket_availability(session: AsyncSession, actor_id: str) -> Availability:
    try:
        presence = PresenceService(session, actor_id=actor_id, policy=await published_life_policy(session))
        view = await presence.snapshot()
        scene = await presence.scene()
    except Exception as exc:  # noqa: BLE001 - no observed state; do not invent a delay
        logger.info("有空度读取失败，按有空处理: %s", type(exc).__name__)
        return FREE
    actual = read_availability(
        presence_availability=view.availability, scene_state=scene.state,
        scene_activity_id=scene.activity_id, scene_expired=scene.expired,
    )
    neutral = read_availability(presence_availability=view.availability, scene_state=None)
    if actual == neutral:
        return actual
    try:
        restricted = await CalendarLineage(session, actor_id).scene(scene)
    except Exception as exc:  # noqa: BLE001 - never pass an unverified label to ordinary chat
        logger.info("日程来源无法核验，省略场景: %s", type(exc).__name__)
        restricted = True
    return Availability(actual.kind, ordinary_kind=neutral.kind) if restricted else actual
