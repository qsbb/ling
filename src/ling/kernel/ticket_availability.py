"""Read private scheduling context once, independently projecting ordinary dialogue evidence."""
import logging
from datetime import datetime

from sqlalchemy.ext.asyncio import AsyncSession

from ling.domains.agenda.timeline import boundary_view
from ling.domains.attention.availability import FREE, Availability, read_availability
from ling.domains.presence.body import rest
from ling.domains.presence.service import PresenceService
from ling.infra.models import utcnow
from ling.kernel.calendar_lineage import CalendarLineage
from ling.settings.service import published_life_policy

logger = logging.getLogger(__name__)


async def current_ticket_availability(
    session: AsyncSession, actor_id: str, *, now: datetime | None = None,
) -> Availability:
    try:
        presence = PresenceService(session, actor_id=actor_id, policy=await published_life_policy(session))
        now = now or utcnow()
        actual_rest = await rest(session, actor_id, now)
        if actual_rest.occupied:
            return Availability("asleep" if actual_rest.mode == "sleep" else "rest")
        view = await presence.snapshot(now=now)
        scene = await presence.scene(now=now)
        if (scene.state == "rest" and not scene.activity_id) or scene.expired:
            # Preserve the scheduled quiet interval, without claiming actual sleep.
            plan = await boundary_view(session, actor_id=actor_id, now=now)
            if plan.sleep:
                neutral = read_availability(
                    presence_availability=view.availability, scene_state=None,
                )
                return Availability("asleep", ordinary_kind=neutral.kind)
            if plan.has_plan and scene.state == "rest" and not scene.activity_id:
                return read_availability(presence_availability=view.availability, scene_state=None)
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
