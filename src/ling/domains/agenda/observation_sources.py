"""The agenda reads opted-in projections, never arbitrary configuration or messages."""

from __future__ import annotations

from collections.abc import Awaitable, Callable, Iterable
from datetime import datetime, timedelta
from typing import TYPE_CHECKING
from zoneinfo import ZoneInfo

from sqlalchemy import select

from ling.domains.agenda.intents import IntentService
from ling.domains.agenda.observation import (
    Audience,
    Mode,
    Observation,
    ObservationRegistry,
    ObservationSource,
    ObserveRequest,
    OfferedFact,
)
from ling.infra.agenda_source_refs import ACTOR_FACT_LIMIT, authored_version
from ling.infra.models import (
    AgendaObservationControlRow,
    AgendaObservationItemRow,
)

if TYPE_CHECKING:
    from sqlalchemy.ext.asyncio import AsyncSession

    from ling.config import Settings


ExtraSource = Callable[["AsyncSession", "Settings | None"], ObservationSource]
_extra_sources: dict[str, ExtraSource] = {}


def register_agenda_source(identity: str, factory: ExtraSource) -> None:
    """Explicit module registration. Loading arbitrary adapters from state/config is not allowed."""
    if not identity or identity in _extra_sources:
        raise ValueError("agenda source already registered")
    _extra_sources[identity] = factory


async def agenda_contact_paused(db: AsyncSession, actor_id: str) -> bool:
    row = await db.get(AgendaObservationControlRow, actor_id, populate_existing=True)
    return bool(row and row.contact_paused)


# Alias used by the agenda and present deployment's optional contact chain.
scheduled_contact_paused = agenda_contact_paused


def _content_text(value: object, limit: int) -> str:
    return value.strip()[:limit] if isinstance(value, str) else ""


def guarded_source(
    db: AsyncSession,
    identity: str,
    label: str,
    read: Callable[[ObserveRequest], Awaitable[Iterable[OfferedFact]]],
    **opts: object,
) -> ObservationSource:
    async def safe_read(request: ObserveRequest) -> Iterable[OfferedFact]:
        # A failed optional database projection cannot abort the surrounding plan transaction.
        async with db.begin_nested():
            return tuple(await read(request))

    return ObservationSource(identity, label, safe_read, **opts)  # type: ignore[arg-type]


def _registry(db: AsyncSession, settings: Settings | None) -> ObservationRegistry:
    async def authored(q: ObserveRequest) -> Iterable[OfferedFact]:
        # This is the explicitly offered collection, not the settings or memory store.
        rows = (await db.scalars(
            select(AgendaObservationItemRow).where(
                AgendaObservationItemRow.actor_id == q.actor_id,
                AgendaObservationItemRow.enabled.is_(True),
            ).order_by(AgendaObservationItemRow.updated_at.desc(), AgendaObservationItemRow.key)
            .limit(ACTOR_FACT_LIMIT).execution_options(populate_existing=True)
        )).all()
        for_row: list[OfferedFact] = []
        for row in rows:
            c = row.content
            if not isinstance(c, dict):
                continue
            status = c.get("status") or "known"
            if status not in ("known", "unknown", "missing"):
                continue
            for_row.append(OfferedFact(
                key=row.key, actor_id=q.actor_id, kind="作者明示供角色感知",
                revision=authored_version(row),
                label=_content_text(c.get("label"), 80), text=_content_text(c.get("text"), 300),
                value=c.get("value"), unit=_content_text(c.get("unit"), 24),
                explanation=_content_text(c.get("explanation"), 160), status=status,
                observed_at=row.updated_at, valid_from=row.valid_from, valid_until=row.valid_until,
            ))
        return for_row

    async def intentions(q: ObserveRequest) -> Iterable[OfferedFact]:
        if q.mode == "outline":
            return []  # Outline already exposes signed future-intention aliases for preparation.
        day = q.scope_start.astimezone(ZoneInfo(q.timezone)).date()
        rows = await IntentService(db, actor_id=q.actor_id).list_active(
            start_day=day, end_day=day + timedelta(days=7), limit=8, now=q.now,
        )
        return [OfferedFact(
            row.intention_id, q.actor_id, "未来意向，不是约定或经历", str(row.horizon_rev),
            text=f"{row.title[:100]}（{row.state}，{row.target_start_day} 至 {row.target_end_day}）",
        ) for row in rows if row.visibility in {"actor_private", "public"}]

    if settings is not None and not settings.agenda_observation_enabled:
        # Keep legacy body context for an explicit invitation, not authored or new sources.
        factory = _extra_sources.get("presence")
        return ObservationRegistry([factory(db, settings)] if factory else [])
    registry = ObservationRegistry([
        guarded_source(db, "authored", "供角色感知的作者条目", authored),
        guarded_source(db, "intentions", "未来意向", intentions),
    ])
    for identity, factory in sorted(_extra_sources.items()):
        source = factory(db, settings)
        if source.identity != identity:
            raise ValueError("source identity changed after module registration")
        registry.register(source)
    return registry


async def observe_agenda(
    db: AsyncSession,
    *,
    actor_id: str,
    mode: Mode,
    now: datetime,
    timezone: str = "UTC",
    scope_start: datetime | None = None,
    scope_end: datetime | None = None,
    subject_id: str | None = None,
    audience: Audience = "actor",
    target: str | None = None,
    budget: int = 420,
    settings: Settings | None = None,
) -> Observation:
    request = ObserveRequest(
        actor_id=actor_id, mode=mode, now=now, timezone=timezone,
        scope_start=scope_start or now, scope_end=scope_end or now + timedelta(hours=12),
        subject_id=subject_id, audience=audience, target=target, budget=budget,
    )
    return await _registry(db, settings).observe(request)
