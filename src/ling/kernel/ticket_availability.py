"""普通私聊按真实占用排队，给对话的原因仍受来源可见性限制。"""
import logging
from datetime import datetime

from sqlalchemy.ext.asyncio import AsyncSession

from ling.domains.attention.availability import FREE, Availability
from ling.infra.models import utcnow
from ling.kernel.attention_state import current_attention

logger = logging.getLogger(__name__)


async def current_ticket_availability(
    session: AsyncSession, actor_id: str, *, now: datetime | None = None,
) -> Availability:
    try:
        return (await current_attention(session, actor_id, now or utcnow())).availability
    except Exception as exc:  # noqa: BLE001 - no observed state; do not invent a delay
        logger.info("有空度读取失败，按有空处理: %s", type(exc).__name__)
        return FREE
