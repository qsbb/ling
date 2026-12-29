"""Identify a free moment without exposing conversation text or work contents."""

from dataclasses import dataclass
from datetime import datetime, timedelta

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from ling.domains.delivery_keys import digest
from ling.domains.presence.clock import interval
from ling.infra.coordination import DANGLING_TURN_MINUTES
from ling.infra.models import (
    ActivityForeground,
    ActivityRow,
    PresenceState,
    SpeakLeaseRow,
    Turn,
    Window,
)


@dataclass(frozen=True)
class Rest:
    mode: str
    until: datetime | None
    generation: int

    @property
    def occupied(self) -> bool:
        return self.mode in {"sleep", "rest"}


async def rest(db: AsyncSession, actor: str, now: datetime) -> Rest:
    body = await db.scalar(select(PresenceState.body).where(PresenceState.actor_id == actor)) or {}
    mode = interval(body, now)
    return Rest(
        mode,
        datetime.fromisoformat(body["until"]) if mode != "awake" else None,
        body.get("generation", 0),
    )


async def attention(db: AsyncSession, actor: str, now: datetime) -> str | None:
    state = await rest(db, actor, now)
    if state.occupied:
        return None
    turns = select(Turn.id).join(Window, Window.id == Turn.window_id).where(Window.actor_id == actor)
    if await db.scalar(turns.where(
        Turn.state.in_(("pending", "streaming", "stopping")),
        Turn.updated_at >= now - timedelta(minutes=DANGLING_TURN_MINUTES),
    ).limit(1)):
        return None
    focus = await db.get(ActivityForeground, actor, populate_existing=True)
    latest = await db.scalar(turns.order_by(Turn.created_at.desc(), Turn.id).limit(1))
    return digest([latest, focus.receipt_ref if focus else None, state.generation])


async def idle_attention(db: AsyncSession, actor: str, now: datetime) -> str | None:
    """A voluntary return to a question must also wait for work and speech to finish."""
    value = await attention(db, actor, now)
    if value is None or await db.scalar(select(SpeakLeaseRow.actor_id).where(
        SpeakLeaseRow.actor_id == actor, SpeakLeaseRow.expires_at > now,
    ).limit(1)):
        return None
    if await db.scalar(select(ActivityRow.id).where(
        ActivityRow.actor_id == actor, ActivityRow.state == "running",
    ).limit(1)):
        return None
    return value
