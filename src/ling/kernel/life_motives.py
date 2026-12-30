"""Read private motives into an existing choice and fence that choice before use."""

from __future__ import annotations

import hashlib
from collections.abc import Callable
from dataclasses import dataclass, replace
from datetime import datetime, timedelta

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from ling.config import Settings
from ling.domains.agenda.observation import estimate_fact_tokens
from ling.domains.agenda.timeline import resolve_plan_timezone
from ling.domains.understanding import motives
from ling.infra.motives import LifeMotive
from ling.kernel import solitude_sources as originals
from ling.models.quota import local_day
from ling.ports.config import EffectiveConfig

BASIS_PREFIX = "motive_access:"


def enabled(settings: Settings) -> bool:
    return bool(settings.autonomous_life_enabled and settings.life_motives_enabled)


def can_retain(cfg: EffectiveConfig) -> bool:
    return cfg.memory.max_injected_memories > 0 and not cfg.memory.records_on_request


@dataclass(frozen=True)
class MotiveView:
    ident: str
    revision: int
    privacy_revision: int
    state: str
    text: str
    tension: str | None
    updated_at: datetime
    sources: dict[str, str]

    def model_fact(self, alias: str) -> dict:
        data = {"id": alias, "text": self.text, "state": self.state, "kind": "本人当前意愿，不是事实"}
        if self.tension:
            data["tension"] = self.tension
        return data


@dataclass(frozen=True)
class MotiveProjection:
    items: tuple[MotiveView, ...] = ()
    can_remember: bool = False
    persona_id: str = ""
    config_revision: int = 0

    def fitting(self, accepts: Callable[[MotiveProjection], bool]) -> MotiveProjection:
        """Retain the paired wish and reservation together, trying later options if one cannot fit."""
        if not self.items or accepts(self):
            return self
        selected = replace(self, items=())
        for item in self.items:
            candidate = replace(selected, items=(*selected.items, item))
            if accepts(candidate):
                selected = candidate
        return selected

    def aliases(self, *, prefix: str = "") -> dict[str, MotiveView]:
        return {f"{prefix}m{n}": value for n, value in enumerate(self.items, 1)}

    def wire(self, *, prefix: str = "") -> list[dict]:
        return [item.model_fact(alias) for alias, item in self.aliases(prefix=prefix).items()]

    @property
    def facts(self) -> list[dict]:
        return self.wire()

    @property
    def versions(self) -> dict[str, int]:
        return {item.ident: item.revision for item in self.items}

    @property
    def refs(self) -> dict[str, str]:
        result = {}
        for item in self.items:
            result.update(item.sources)
            result[BASIS_PREFIX + item.ident] = str(item.privacy_revision)
        return result


def view(row: LifeMotive) -> MotiveView:
    return MotiveView(
        row.id, row.revision, row.privacy_revision, row.state, row.text or "", row.tension,
        row.updated_at, dict(row.sources),
    )


async def read_motive_projection(
    db: AsyncSession, settings: Settings, *, cfg: EffectiveConfig, now: datetime,
    budget: int | None = 420, active_only: bool = False, alongside: dict[str, str] | None = None,
) -> MotiveProjection:
    if not enabled(settings) or not can_retain(cfg):
        return MotiveProjection()
    since = now - timedelta(days=cfg.memory.max_retention_days)
    rows = await motives.live_rows(db, actor=settings.actor_id, persona=cfg.persona_id, since=since)
    if active_only:
        rows = [row for row in rows if row.state == "active"]
    if not rows:
        return MotiveProjection((), True, cfg.persona_id, cfg.revision)
    timezone, _ = await resolve_plan_timezone(db)
    day = local_day(now, timezone)
    # A recent change can be seen first. Other equally eligible matters rotate
    # independently of retrieval order, never by an inferred motivation score.
    ordered = rows[:1] + sorted(
        rows[1:], key=lambda item: hashlib.sha256(f"{day}:{item.id}".encode()).digest(),
    )
    entries: list[MotiveView] = []
    # A private decision may already depend on earlier work or a prior thought.
    # Keep other eligible motives when one would exceed the provenance ledger.
    bound = dict(alongside or {})
    limit = cfg.memory.max_injected_memories
    for row in ordered:
        if row.updated_at > now or (row.state == "shelved" and local_day(row.updated_at, timezone) >= day):
            continue
        if not row.sources or await originals.available(db, settings, row.sources, now=now) is not True:
            continue
        item = view(row)
        candidate_refs = {**row.sources, BASIS_PREFIX + row.id: str(row.privacy_revision)}
        if any(k in bound and bound[k] != v for k, v in candidate_refs.items()):
            continue
        packet = [v.model_fact(f"m{n}") for n, v in enumerate([*entries, item], 1)]
        if len(set(candidate_refs) | set(bound)) >= originals.MAX_SOURCES:
            continue
        if budget is not None and estimate_fact_tokens(packet) > budget:
            continue
        entries.append(item)
        bound.update(candidate_refs)
        if len(entries) >= limit:
            break
    return MotiveProjection(tuple(entries), True, cfg.persona_id, cfg.revision)


async def current(
    db: AsyncSession, settings: Settings, projection: MotiveProjection, *, now: datetime,
    cfg: EffectiveConfig | None = None, lock: bool = False,
) -> bool:
    # Outside a feature's active packet there is nothing to revalidate.
    if not projection.persona_id:
        return True
    if cfg is None:
        from ling.kernel.solitude import config

        cfg = await config(db, settings)
    if (not enabled(settings) or not can_retain(cfg) or cfg.persona_id != projection.persona_id
            or cfg.revision != projection.config_revision):
        return False
    if not projection.items:
        return True
    q = select(LifeMotive.id, LifeMotive.revision).where(
        LifeMotive.actor_id == settings.actor_id, LifeMotive.persona_id == cfg.persona_id,
        LifeMotive.id.in_(projection.versions), LifeMotive.state.in_(motives.VISIBLE),
        LifeMotive.created_at >= now - timedelta(days=cfg.memory.max_retention_days),
        LifeMotive.updated_at <= now,
    ).order_by(LifeMotive.id)
    rows = await db.execute(q.with_for_update() if lock else q)
    return dict(rows.tuples().all()) == projection.versions and (
        await originals.available(db, settings, projection.refs, now=now, lock=lock) is True
    )


async def provenance_current(
    db: AsyncSession, settings: Settings, wanted: dict[str, str], *, now: datetime,
    lock: bool = False,
) -> bool:
    # Only the source's access revision is durable. Changing one's mind is not
    # erasure. An owner correction or erasure cannot resurrect a derivative.
    if not wanted or not enabled(settings):
        return not wanted
    from ling.kernel.solitude import config

    cfg = await config(db, settings)
    if not can_retain(cfg):
        return False
    identities = {key.removeprefix(BASIS_PREFIX): value for key, value in wanted.items()}
    if any(not k.startswith("motive_") or len(k) > 64 for k in identities):
        return False
    q = select(LifeMotive.id, LifeMotive.privacy_revision).where(
        LifeMotive.actor_id == settings.actor_id, LifeMotive.persona_id == cfg.persona_id,
        LifeMotive.id.in_(identities), LifeMotive.state != "erased",
        LifeMotive.created_at >= now - timedelta(days=cfg.memory.max_retention_days),
        LifeMotive.updated_at <= now,
    ).order_by(LifeMotive.id)
    rows = await db.execute(q.with_for_update() if lock else q)
    return {ident: str(version) for ident, version in rows} == identities


async def commit(
    db: AsyncSession, settings: Settings, *, cfg: EffectiveConfig, now: datetime, opportunity: str,
    proposal: motives.MotiveChange, target: MotiveView | None, sources: dict[str, str],
) -> str:
    """Caller has already fenced the actual model's inputs and holds the publication lock."""
    if not enabled(settings) or not can_retain(cfg):
        return "motive_unavailable"
    if proposal.decision == "remember_motive":
        if not sources or len(sources) >= originals.MAX_SOURCES:
            return "motive_unavailable"
        motives.remember(
            db, actor=settings.actor_id, persona=cfg.persona_id,
            opportunity=opportunity, now=now, change=proposal, sources=sources,
        )
    else:
        if not target:
            return "motive_unavailable"
        row = await motives.exact(db, actor=settings.actor_id, persona=cfg.persona_id, ident=target.ident, lock=True)
        if row is None or row.revision != target.revision:
            return "motive_changed"
        if not motives.set_state(row, change=proposal, now=now, sources=sources):
            return "motive_unchanged"
    return proposal.decision
