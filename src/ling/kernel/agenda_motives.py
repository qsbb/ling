"""Private, revocable wishes for the actor's own time, with no contact authority."""
from __future__ import annotations

from collections.abc import Iterable
from datetime import timedelta
from typing import TYPE_CHECKING

from sqlalchemy import select

from ling.domains.agenda.observation import ObservationSource, ObserveRequest, OfferedFact
from ling.domains.agenda.observation_sources import autonomous_life_paused, guarded_source
from ling.domains.understanding import motives
from ling.infra.motives import LifeMotive

if TYPE_CHECKING:
    from sqlalchemy.ext.asyncio import AsyncSession

    from ling.config import Settings
    from ling.kernel.life_motives import MotiveView
    from ling.ports.config import EffectiveConfig

_KIND = "私人牵挂，可为自己留时间，也可改主意。不能作为联系依据或外发内容"


def _wish(actor: str, item: MotiveView) -> OfferedFact:
    text = item.text
    if item.tension:
        text += f"\n同时有顾虑：{item.tension}"
    return OfferedFact(
        f"{item.ident}:{motives.source_version(item.sources)}", actor, _KIND,
        f"{item.revision}:{item.privacy_revision}", text=text, observed_at=item.updated_at,
        retained_revision=str(item.privacy_revision),
    )


async def _retained(
    db: AsyncSession, settings: Settings, cfg: EffectiveConfig, q: ObserveRequest, keys: frozenset[str],
) -> list[OfferedFact]:
    from ling.kernel import solitude_sources

    requested: dict[str, set[str]] = {}
    for key in keys:
        ident, _, version = key.partition(":")
        if ident.startswith("motive_") and len(ident) <= 64 and len(version) == 64:
            requested.setdefault(ident, set()).add(version)
    if not requested:
        return []
    rows = await db.scalars(select(LifeMotive).where(
        LifeMotive.actor_id == q.actor_id, LifeMotive.persona_id == cfg.persona_id,
        LifeMotive.id.in_(requested), LifeMotive.state != "erased",
        LifeMotive.created_at >= q.now - timedelta(days=cfg.memory.max_retention_days),
        LifeMotive.updated_at <= q.now,
    ).execution_options(populate_existing=True))
    facts = []
    # An original activity can refer to an earlier schedule. A cycle is not proof.
    memo = "agenda.motive_origins"
    root = memo not in db.info
    checked = db.info.setdefault(memo, {})
    try:
        for row in rows:
            for version in requested[row.id]:
                key = f"{row.id}:{version}"
                sources = row.sources
                if motives.source_version(sources) != version:
                    sources = (row.prior_sources or {}).get(version, {})
                if not sources or motives.source_version(sources) != version:
                    continue
                if key not in checked:
                    checked[key] = False
                    checked[key] = await solitude_sources.available(db, settings, sources, now=q.now) is True
                if checked[key]:
                    # Never put superseded text back into a new decision.
                    facts.append(OfferedFact(
                        key, q.actor_id, _KIND, str(row.revision), text="已核验原依据",
                        retained_revision=str(row.privacy_revision),
                    ))
    finally:
        if root:
            db.info.pop(memo, None)
    return facts


def motive_source(db: AsyncSession, settings: Settings | None) -> ObservationSource:
    async def read(q: ObserveRequest, keys: frozenset[str] | None = None) -> Iterable[OfferedFact]:
        from ling.kernel import life_motives, solitude

        if (
            not settings or q.actor_id != settings.actor_id or not settings.agenda_observation_enabled
            or q.audience != "actor" or q.subject_id is not None or q.mode not in {"outline", "refine", "replan"}
            or not life_motives.enabled(settings) or await autonomous_life_paused(db, q.actor_id)
        ):
            return ()
        cfg = await solitude.config(db, settings)
        if not life_motives.can_retain(cfg):
            return ()
        if keys is not None:
            return await _retained(db, settings, cfg, q, keys)
        # Do not displace active wishes with shelved ones. The final planning
        # request still budgets the whole set against its actual model.
        projection = await life_motives.read_motive_projection(
            db, settings, cfg=cfg, now=q.now, active_only=True, budget=None,
        )
        return [_wish(q.actor_id, item) for item in projection.items]

    return guarded_source(db, "life_motive", "自己的牵挂", read, resolve=read)
