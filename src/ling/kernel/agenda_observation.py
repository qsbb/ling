"""Composition of opt-in life state sources; the agenda consumes only their projections."""
from __future__ import annotations

from collections.abc import Iterable
from datetime import datetime, timedelta
from typing import TYPE_CHECKING

from sqlalchemy import or_, select

from ling.domains.activity_sources import source_current
from ling.domains.agenda.observation import ObservationSource, ObserveRequest, OfferedFact
from ling.domains.agenda.observation_sources import guarded_source, register_agenda_source
from ling.domains.evidence import EvidenceKind, parse_completion_evidence
from ling.domains.memory.self_timeline import SelfTimelineService
from ling.domains.persona.living_state import LIVING_STATE_FILENAME, LivingStateStore
from ling.domains.presence.body import rest
from ling.domains.presence.service import PresenceService
from ling.infra.agenda_source_refs import source_timestamp
from ling.infra.models import (
    ActivityRow,
    AffectState,
    GoalRow,
    Message,
    PresenceState,
    ProactiveOpportunity,
)
from ling.kernel.agenda_contact_feedback import verified_contact_feedback
from ling.ports.agenda import REASON_SCHEDULE_CONTACT
from ling.settings.service import published_life_policy

if TYPE_CHECKING:
    from sqlalchemy.ext.asyncio import AsyncSession

    from ling.config import Settings

_installed = False

def _clip(value: object, limit: int) -> str:
    return value.strip()[:limit] if isinstance(value, str) else ""


def _sources(db: AsyncSession, settings: Settings | None) -> dict[str, ObservationSource]:
    async def body(q: ObserveRequest) -> Iterable[OfferedFact]:
        row = await db.get(PresenceState, q.actor_id, populate_existing=True)
        if row is None:
            return [OfferedFact(
                "presence", q.actor_id, "模拟身体", "missing",
                label="尚无已记录的身体观察", status="missing", volatile=True,
            )]
        presence = PresenceService(db, actor_id=q.actor_id, policy=await published_life_policy(db))
        neutral = await presence.planning(q.now)
        snapshot = await presence.snapshot(now=q.now)
        descriptions = {
            "energy": ("精力", "模拟精力余量"),
            "satiety": ("饱腹度", "启用进食模拟时的饱腹程度"),
            "water": ("水分余量", "启用饮水模拟时的模拟水分"),
            "load": ("社交负担", "角色当前的模拟社交负荷"),
        }
        values = {**neutral, "load": snapshot.social_load}
        facts = [OfferedFact(
            key, q.actor_id, "模拟身体", str(row.revision), label=label, value=values[key],
            unit="/100", explanation=meaning, volatile=True,
        ) for key, (label, meaning) in descriptions.items() if key in values]
        sleep = await rest(db, q.actor_id, q.now)
        facts.append(OfferedFact(
            "rest", q.actor_id, "模拟身体", str(row.revision),
            label="当前作息状态", value=sleep.mode, volatile=True,
        ))
        return facts

    def affect_projection(row: AffectState, sample: datetime, *, legacy: bool = False) -> OfferedFact | None:
        age = (sample - row.updated_at).total_seconds() / 3600
        strength = max(0., float(row.intensity) - float(row.decay_per_hour) * age)
        if strength <= 0:
            return None
        return OfferedFact(
            "global_affect" if legacy else row.id, row.actor_id, "对自己的感受", source_timestamp(row.updated_at),
            text=f"情绪：{row.emotion}，当前强度 {strength:.2f}/1。", observed_at=row.updated_at,
            sampled_at=None if legacy else sample,
        )

    async def affect(q: ObserveRequest, keys: frozenset[str] | None = None) -> Iterable[OfferedFact]:
        # Read the current permitted original. Reproduce the earlier numeric sample
        # only if that exact row/revision is still available; time alone is not erasure.
        legacy = keys == frozenset({"global_affect"}) and q.binding_time is None
        at = q.binding_time or q.now
        query = select(AffectState).where(
            AffectState.actor_id == q.actor_id,
            AffectState.scope == "global",
            AffectState.updated_at <= at,
        ).order_by(AffectState.intensity.desc(), AffectState.updated_at.desc())
        query = query.limit(1) if keys is None or legacy else query.where(AffectState.id.in_(keys))
        rows = await db.scalars(query.execution_options(populate_existing=True))
        return [fact for row in rows if (fact := affect_projection(row, at, legacy=legacy))]

    async def living_state(q: ObserveRequest) -> Iterable[OfferedFact]:
        if settings is None:
            return []
        state = LivingStateStore(settings.data_dir / LIVING_STATE_FILENAME).get(q.actor_id)
        if not state:
            return []
        # Keep the stored source and key stable for revalidation. Include provenance
        # in the revision so even a manual confirmation of an equal value is visible.
        return [OfferedFact(
            "last_self_assessment", q.actor_id, "角色状态",
            f"{state.mood_source}:{state.mood_label[:40]}:{state.battery_source}:{state.social_battery:.2f}",
            text=state.observation(),
        )]

    async def goals(q: ObserveRequest, keys: frozenset[str] | None = None) -> Iterable[OfferedFact]:
        query = select(GoalRow).where(
            GoalRow.actor_id == q.actor_id, GoalRow.state == "active",
        ).order_by(GoalRow.updated_at.desc(), GoalRow.id)
        query = query.limit(8) if keys is None else query.where(GoalRow.id.in_(keys))
        rows = await db.scalars(query.execution_options(populate_existing=True))
        return [OfferedFact(
            row.id, q.actor_id, "仍在意的目标", source_timestamp(row.updated_at),
            text=_clip(row.title, 100),
            explanation=_clip(row.note, 120), observed_at=row.updated_at,
        ) for row in rows if _clip(row.title, 100)]

    async def actual(q: ObserveRequest, keys: frozenset[str] | None = None) -> Iterable[OfferedFact]:
        # Most recent witnessed actions, not scheduled segment titles.
        visibility = ("public",) if q.audience == "recipient" else ("public", "actor_private")
        records = await SelfTimelineService(db, actor_id=q.actor_id).library_records(
            allow_actor_private=q.audience == "actor",
            since=q.now - timedelta(days=3) if keys is None else None,
            limit=5 if keys is None else None, experience_ids=keys,
        )
        items: list[OfferedFact] = [
            OfferedFact(
                exp.id, q.actor_id, f"有证据的经过（{exp.origin}）", source_timestamp(exp.updated_at),
                text=_clip(exp.summary, 130), observed_at=exp.occurred_at,
                visibility="public" if exp.visibility == act.visibility == "public" else "actor_private",
            )
            for exp, act in records if exp.occurred_at <= q.now and _clip(exp.summary, 130)
        ]
        if q.audience == "recipient":
            return items
        busy_query = select(ActivityRow).where(
            ActivityRow.actor_id == q.actor_id, ActivityRow.state == "running",
            ActivityRow.visibility.in_(visibility), ActivityRow.started_at <= q.now,
        ).order_by(ActivityRow.started_at.desc(), ActivityRow.id)
        busy_query = busy_query.limit(1) if keys is None else busy_query.where(ActivityRow.id.in_(keys))
        for busy in await db.scalars(busy_query):
            # Do not project arbitrary checkpoint keys (tool inputs, credentials or private content).
            has_source = await source_current(db, busy)
            description = (_clip(busy.simulation_action, 100) if has_source else "") or f"正在进行{busy.kind}"
            items.append(OfferedFact(
                busy.id, q.actor_id, f"实际进行状态（{busy.origin}）", source_timestamp(busy.updated_at),
                text=description, observed_at=busy.started_at, required=True,
            ))
        simulated_q = select(ActivityRow).where(
            ActivityRow.actor_id == q.actor_id, ActivityRow.origin == "simulated",
            ActivityRow.state == "completed", ActivityRow.visibility.in_(visibility),
            ActivityRow.ended_at <= q.now,
            ActivityRow.simulation_observed_at.is_not(None),
        ).order_by(ActivityRow.ended_at.desc(), ActivityRow.id)
        if keys is None:
            simulated_q = simulated_q.where(ActivityRow.ended_at >= q.now - timedelta(days=3)).limit(3)
        else:
            simulated_q = simulated_q.where(ActivityRow.id.in_(keys))
        for activity in await db.scalars(simulated_q):
            kind, summary = parse_completion_evidence(activity.completion_evidence)
            if kind is not EvidenceKind.simulated_outcome or not summary or not await source_current(db, activity):
                continue
            items.append(OfferedFact(
                activity.id, q.actor_id, "已记录的模拟活动，不是现实动作", source_timestamp(activity.updated_at),
                text=_clip(summary, 120), observed_at=activity.ended_at,
            ))
        return items


    async def action_records(q: ObserveRequest, keys: frozenset[str] | None = None) -> Iterable[OfferedFact]:
        # Outcome is not the plan. Retain confirmed provider handoff vs unknown/declined separately.
        where = [
            ProactiveOpportunity.actor_id == q.actor_id,
            ProactiveOpportunity.reason_code == REASON_SCHEDULE_CONTACT,
            ProactiveOpportunity.created_at <= q.now,
            or_(ProactiveOpportunity.delivery_operation_id.is_not(None),
                ProactiveOpportunity.acknowledgement.is_not(None)),
        ]
        if q.subject_id:
            where.append(ProactiveOpportunity.subject_id == q.subject_id)
        query = select(ProactiveOpportunity).where(*where).order_by(ProactiveOpportunity.created_at.desc())
        query = (
            query.where(ProactiveOpportunity.created_at >= q.now - timedelta(days=3)).limit(8)
            if keys is None else query.where(ProactiveOpportunity.id.in_(keys))
        )
        rows = await db.scalars(query.execution_options(populate_existing=True))
        facts: list[OfferedFact] = []
        statements = {
            "promised": "对方明确说愿意，实际交接仍待核实，不重复问同一件事。",
            "declined": "对方明确拒绝这次请求，不重复询问。",
            "fulfilled": "对方明确表示已交接；这是对方陈述，不是独立的实物验证。",
        }
        for row in rows:
            unknown = row.delivery_state in ("unknown", "uncertain", "submitted")
            status = await verified_contact_feedback(db, row, now=q.now)
            acknowledgement = str(status) if str(status) in statements else None
            proof = None
            if acknowledgement:
                proof = await db.scalar(select(Message.created_at).where(Message.id == row.acknowledged_message_id))
            if acknowledgement:
                record = statements[acknowledgement]
            elif unknown:
                record = "原联系结果待核实，不重复发送。"
            elif row.state == "sent":
                record = "平台报告已发送；不能推断已读、答应或履行。"
            else:
                record = "已有相关操作记录，未证明履行。"
            facts.append(OfferedFact(
                row.id, q.actor_id, "联系执行记录",
                f"{row.state}:{row.delivery_state}:{acknowledgement}", text=record,
                subject_id=row.subject_id, required=unknown,
                observed_at=proof or row.sent_at or row.created_at,
            ))
        return facts

    return {
        "action_receipt": guarded_source(db, "action_receipt", "联系执行记录", action_records, resolve=action_records),
        "presence": guarded_source(db, "presence", "模拟身体", body, change_tracked=False),
        "affect": guarded_source(db, "affect", "角色感受", affect, resolve=affect),
        "self_assessment": guarded_source(db, "self_assessment", "角色状态", living_state),
        "goals": guarded_source(db, "goals", "当前目标", goals, resolve=goals),
        "actual": guarded_source(
            db, "actual", "实际活动和源证据", actual, resolve=actual, audiences=frozenset({"actor", "recipient"}),
        ),
    }


def install_default_agenda_sources() -> None:
    global _installed
    if _installed:
        return
    for identity in ("presence", "affect", "self_assessment", "goals", "actual", "action_receipt"):
        def factory(db: AsyncSession, settings: Settings | None, key: str = identity) -> ObservationSource:
            return _sources(db, settings)[key]

        # These live projections use domain-specific checks. Resolving them as
        # plan dependencies can read the very plan being validated.
        register_agenda_source(identity, factory, track_plan_inputs=False)
    _installed = True
