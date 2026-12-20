"""Pass expiring observations to memory in the archive transaction."""

import logging
from dataclasses import dataclass
from datetime import datetime

from sqlalchemy.ext.asyncio import AsyncSession

from ling.domains.media.sediment import (
    DEFAULT_EXPIRE_MARGIN_HOURS,
    DEFAULT_LOOKBACK_DAYS,
    expiring_observations,
)
from ling.domains.memory.media import accept_media_observation
from ling.domains.memory.service import MemoryService
from ling.settings.service import published_memory_policy

logger = logging.getLogger(__name__)


@dataclass
class SedimentOutcome:
    scanned: int = 0
    written: int = 0
    skipped: int = 0
    already: int = 0

    @property
    def did_something(self) -> bool:
        return self.written > 0


async def sediment_expired_evidence(
    session: AsyncSession,
    *,
    actor_id: str,
    now: datetime | None = None,
    lookback_days: int = DEFAULT_LOOKBACK_DAYS,
    expire_margin_hours: int = DEFAULT_EXPIRE_MARGIN_HOURS,
) -> SedimentOutcome:
    items = await expiring_observations(
        session,
        actor_id=actor_id,
        now=now,
        lookback_days=lookback_days,
        expire_margin_hours=expire_margin_hours,
    )
    outcome = SedimentOutcome(scanned=len(items))
    if not items:
        return outcome
    service = MemoryService(session, policy=await published_memory_policy(session))
    for item in items:
        result = await accept_media_observation(service, item)
        if result == "already":
            outcome.already += 1
        elif result == "written":
            outcome.written += 1
        else:
            outcome.skipped += 1
    if outcome.written:
        logger.info(
            "媒体沉降扫描 %d 条，写入 %d 条记忆，跳过 %d 条，已有 %d 条",
            outcome.scanned,
            outcome.written,
            outcome.skipped,
            outcome.already,
        )
    return outcome
