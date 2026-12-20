"""Purpose-bound reads. Consumers own prompt budgets, decisions and any later writes."""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass
from datetime import datetime

from sqlalchemy.ext.asyncio import AsyncSession

from ling.domains.agenda.observation import ObserveRequest
from ling.domains.presence.service import PresenceService, PresenceView
from ling.infra.models import PresenceState
from ling.ports.config import LifePolicy
from ling.settings.service import published_life_policy


@dataclass(frozen=True, slots=True)
class ChatScope:
    actor_id: str
    now: datetime
    subject_id: str
    window_id: str
    sealed: bool
    is_group: bool
    policy: LifePolicy | None = None


@dataclass(frozen=True, slots=True)
class WorkScope:
    actor_id: str
    now: datetime


@dataclass(frozen=True, slots=True)
class PresenceReading:
    status: PresenceView
    meters: Mapping[str, int]
    revision: int | None


@dataclass(frozen=True, slots=True)
class MaterialReader:
    db: AsyncSession
    request: ObserveRequest | ChatScope | WorkScope

    async def presence(self) -> PresenceReading | None:
        """Use the published meters only for planning and work. No initialization or settlement."""
        q = self.request
        if isinstance(q, ObserveRequest) and q.audience != "actor":
            return None
        if isinstance(q, ChatScope) and q.sealed:
            return None

        # The agenda distinguishes a missing observation from a simulated default.
        # A work slice can still use the domain's neutral defaults in that case.
        row = await self.db.get(PresenceState, q.actor_id, populate_existing=True)
        if row is None and not isinstance(q, WorkScope):
            return None
        policy = q.policy if isinstance(q, ChatScope) else await published_life_policy(self.db)
        service = PresenceService(self.db, actor_id=q.actor_id, policy=policy)
        meters = {} if isinstance(q, ChatScope) else await service.planning(q.now)
        status = await service.snapshot(now=q.now)
        return PresenceReading(status, meters, row.revision if row is not None else None)
