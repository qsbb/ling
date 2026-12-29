"""The agenda reads opted-in projections, never arbitrary configuration or messages."""

from __future__ import annotations

import json
from base64 import urlsafe_b64decode, urlsafe_b64encode
from collections.abc import Awaitable, Callable, Iterable
from dataclasses import replace
from datetime import date, datetime, timedelta
from typing import TYPE_CHECKING
from zoneinfo import ZoneInfo

from sqlalchemy import select
from sqlalchemy.dialects.postgresql import insert

from ling.domains.agenda.intents import IntentService
from ling.domains.agenda.observation import (
    Audience,
    Mode,
    Observation,
    ObservationRegistry,
    ObservationSource,
    ObserveRequest,
    OfferedFact,
    Resolver,
)
from ling.infra.agenda_source_refs import (
    ACTOR_FACT_LIMIT,
    MODULE_REFERENCE_PREFIX,
    authored_version,
    install_plan_resolver,
)
from ling.infra.agenda_source_refs import (
    autonomous_life_epoch as autonomous_life_epoch,
)
from ling.infra.agenda_source_refs import (
    lock_agenda_observation as lock_agenda_observation,
)
from ling.infra.models import (
    AgendaObservationCheckpointRow,
    AgendaObservationControlRow,
    AgendaObservationItemRow,
)

if TYPE_CHECKING:
    from sqlalchemy.ext.asyncio import AsyncSession

    from ling.config import Settings


ExtraSource = Callable[["AsyncSession", "Settings | None"], ObservationSource]
_extra_sources: dict[str, ExtraSource] = {}


def register_agenda_source(identity: str, factory: ExtraSource, *, track_plan_inputs: bool = True) -> None:
    """Explicit module registration. Loading arbitrary adapters from state/config is not allowed."""
    if not identity or identity in _extra_sources:
        raise ValueError("agenda source already registered")

    def registered(db: AsyncSession, settings: Settings | None) -> ObservationSource:
        return replace(factory(db, settings), track_plan_inputs=track_plan_inputs)

    from ling.domains.agenda.timeline import current_calendar_input

    _extra_sources[identity] = registered
    install_plan_resolver(_current_plan_links, calendar=current_calendar_input)


async def _current_plan_links(
    db: AsyncSession, actor: str, now: datetime, refs: frozenset[str],
) -> frozenset[str]:
    """Only a still-registered, accessible original can authorize a retained plan."""
    from ling.config import get_settings

    settings = get_settings()
    if not settings.agenda_observation_enabled:
        return frozenset()
    groups: dict[ObserveRequest, dict[str, set[str]]] = {}
    for ref in refs:
        try:
            code, digest = ref.removeprefix(MODULE_REFERENCE_PREFIX).split(":")
            if len(code) > 4096 or len(digest) != 64:
                continue
            source, key, mode, tz, start, end, strict, sample = json.loads(
                urlsafe_b64decode(code + "=" * (-len(code) % 4)),
            )
            if (mode not in {"outline", "refine", "replan"} or type(strict) is not bool
                    or not all(isinstance(x, str) and x for x in (source, key, tz, start, end))):
                continue
            request = ObserveRequest(
                actor_id=actor, mode=mode, now=now, timezone=tz, strict_time=strict,
                scope_start=datetime.fromisoformat(start), scope_end=datetime.fromisoformat(end),
                binding_time=datetime.fromisoformat(sample) if sample else None,
            )
            groups.setdefault(request, {}).setdefault(source, set()).add(key)
        except (TypeError, ValueError, UnicodeError):
            continue
    current: set[str] = set()
    for request, names in groups.items():
        registry = ObservationRegistry()
        for name in names:
            factory = _extra_sources.get(name)
            if factory is None:
                continue
            try:
                source_adapter = factory(db, settings)
                if source_adapter.identity == name:
                    registry.register(source_adapter)
            except Exception:
                # A missing adapter cannot authorize a derivative from an older installation.
                continue
        current.update(await registry.plan_links(request, {name: frozenset(keys) for name, keys in names.items()}))
    return refs.intersection(current)


async def autonomous_life_paused(db: AsyncSession, actor_id: str) -> bool:
    return await autonomous_life_epoch(db, actor_id) is None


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
    *,
    resolve: Resolver | None = None,
    audiences: frozenset[Audience] = frozenset({"actor"}),
    change_tracked: bool = True,
) -> ObservationSource:
    async def safe_read(request: ObserveRequest) -> Iterable[OfferedFact]:
        # A failed optional database projection cannot abort the surrounding plan transaction.
        async with db.begin_nested():
            return tuple(await read(request))

    async def safe_resolve(request: ObserveRequest, keys: frozenset[str]) -> Iterable[OfferedFact]:
        assert resolve is not None
        async with db.begin_nested():
            return tuple(await resolve(request, keys))

    return ObservationSource(
        identity, label, safe_read, resolve=safe_resolve if resolve else None,
        audiences=audiences, change_tracked=change_tracked,
    )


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
                explanation=_content_text(c.get("explanation"), 160), status=status, evidence="author_offered",
                observed_at=row.updated_at, valid_from=row.valid_from, valid_until=row.valid_until,
            ))
        return for_row

    async def intentions(q: ObserveRequest) -> Iterable[OfferedFact]:
        planning = q.mode in {"outline", "refine", "replan"}
        day = q.scope_start.astimezone(ZoneInfo(q.timezone)).date()
        rows = await IntentService(db, actor_id=q.actor_id).list_active(
            start_day=day, end_day=day + timedelta(days=7), limit=None if planning else 8, now=q.now,
        )
        return [OfferedFact(
            row.intention_id, q.actor_id, "未来意向，不是约定或经历", str(row.horizon_rev),
            text=f"{row.title if planning else row.title[:100]}（{row.state}，{row.target_start_day} 至 {row.target_end_day}）",
            evidence="plan",
        ) for row in rows if row.visibility in {"actor_private", "public"}]

    if settings is not None and not settings.agenda_observation_enabled:
        # Keep legacy body context for an explicit invitation, not authored or new sources.
        factory = _extra_sources.get("presence")
        return ObservationRegistry([factory(db, settings)] if factory else [])
    registry = ObservationRegistry([
        guarded_source(db, "authored", "供角色感知的作者条目", authored),
        replace(guarded_source(db, "intentions", "未来意向", intentions), projected_elsewhere=frozenset({"outline"})),
    ])
    for identity, factory in sorted(_extra_sources.items()):
        source = factory(db, settings)
        if source.identity != identity:
            raise ValueError("source identity changed after module registration")
        registry.register(source)
    return registry


async def seed_observation_checkpoint(
    db: AsyncSession, *, actor_id: str, plan_day: date, observation: Observation,
) -> None:
    """The first successful outline already considered this version. Never overwrite an existing claim."""
    if observation.source_failure or observation.required_omitted:
        return
    await db.execute(insert(AgendaObservationCheckpointRow).values(
        actor_id=actor_id, plan_day=plan_day, stamp=observation.stamp, generation=0,
    ).on_conflict_do_nothing())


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
    budget: int | None = 420,
    binding_time: datetime | None = None,
    settings: Settings | None = None,
    include_contacts: bool = True,
) -> Observation:
    request = ObserveRequest(
        actor_id=actor_id, mode=mode, now=now, timezone=timezone,
        scope_start=scope_start or now, scope_end=scope_end or now + timedelta(hours=12),
        subject_id=subject_id, audience=audience, target=target, budget=budget,
        strict_time=bool(settings and settings.autonomous_life_enabled), binding_time=binding_time,
        excluded_sources=frozenset() if include_contacts else frozenset({"action_receipt"}),
    )
    return await read_observation(db, request, settings)


async def read_observation(db: AsyncSession, request: ObserveRequest, settings: Settings | None) -> Observation:
    if settings is not None and request.actor_id != settings.actor_id:
        raise ValueError("observation actor does not match the runtime actor")
    return await _registry(db, settings).observe(request)


def observation_dependencies(observation: Observation, request: ObserveRequest) -> dict[str, str]:
    """Storage-only association links. Save no prompts, snippets or guessed references."""
    if request.audience != "actor" or request.subject_id:
        raise ValueError("retained autonomous notes may not depend on a recipient view")
    refs: dict[str, str] = {}
    for item in observation.facts:
        if item.fact.volatile or item.fact.status not in {"known", "unknown", "missing"}:
            continue
        payload = [item.source, item.fact.key, request.mode, request.timezone,
                   request.scope_start.isoformat(), request.scope_end.isoformat()]
        if item.fact.sampled_at is not None:
            payload.append(item.fact.sampled_at.isoformat())
        token = urlsafe_b64encode(json.dumps(payload, separators=(",", ":")).encode()).decode().rstrip("=")
        refs["observation:" + token] = item.binding(retained=True)
    return refs


async def observation_dependencies_current(
    db: AsyncSession, settings: Settings, refs: dict[str, str], *, now: datetime,
) -> bool | None:
    """Re-read original roles/scopes in batches independent of selected alias, ranking, and budget."""
    groups: dict[tuple[Mode, str, str, str, str | None], dict[tuple[str, str], str]] = {}
    try:
        for key, digest in refs.items():
            if not key.startswith("observation:"):
                continue
            code = key.removeprefix("observation:")
            if not code or len(code) > 1600 or not isinstance(digest, str) or len(digest) != 64:
                return False
            source, fact_key, mode, timezone, start, end, *sample = json.loads(
                urlsafe_b64decode(code + "=" * (-len(code) % 4)),
            )
            if len(sample) > 1 or not all(isinstance(part, str) and part
                                         for part in [source, fact_key, mode, timezone, start, end, *sample]):
                return False
            if mode not in {"solitude", "activity", "work"}:
                return False
            groups.setdefault((mode, timezone, start, end, sample[0] if sample else None), {})[(source, fact_key)] = digest
    except (ValueError, TypeError, UnicodeError):
        return False
    if not groups:
        return True
    registry = _registry(db, settings)
    uncertain = False
    for (mode, timezone, start, end, sample), expected in groups.items():
        try:
            request = ObserveRequest(
                actor_id=settings.actor_id, mode=mode, now=now, timezone=timezone,
                scope_start=datetime.fromisoformat(start), scope_end=datetime.fromisoformat(end),
                strict_time=True,
                binding_time=datetime.fromisoformat(sample) if sample else None,
            )
        except ValueError:
            return False
        result = await registry.check_bindings(request, expected)
        if result is False:
            return False
        uncertain |= result is None
    return None if uncertain else True
