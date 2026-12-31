"""Composition of opt-in life state sources; the agenda consumes only their projections."""
from __future__ import annotations

from collections.abc import Iterable
from datetime import datetime, timedelta
from typing import TYPE_CHECKING
from zoneinfo import ZoneInfo

from sqlalchemy import or_, select

from ling.domains.activity_phrasing import displayed_evidence, simulation_label, simulation_text
from ling.domains.activity_sources import source_current
from ling.domains.agenda.observation import (
    Observation,
    ObservationSource,
    ObservedFact,
    ObserveRequest,
    OfferedFact,
)
from ling.domains.agenda.observation_sources import guarded_source, register_agenda_source
from ling.domains.evidence import EvidenceKind, parse_completion_evidence
from ling.domains.evidence_kinds import schedule_choice, schedule_outcome
from ling.domains.presence.body import rest
from ling.domains.presence.service import PresenceService
from ling.infra.agenda_source_refs import source_timestamp
from ling.infra.models import (
    ActivityRow,
    AffectState,
    GoalRow,
    Message,
    ProactiveOpportunity,
)
from ling.kernel.agenda_contact_feedback import verified_contact_feedback
from ling.kernel.agenda_motives import motive_source
from ling.kernel.agenda_progress import progress_source
from ling.kernel.materials import MaterialReader
from ling.ports.agenda import REASON_SCHEDULE_CONTACT, PagePlanningScope

if TYPE_CHECKING:
    from sqlalchemy.ext.asyncio import AsyncSession

    from ling.config import Settings

_installed = False

def _clip(value: object, limit: int) -> str:
    return value.strip()[:limit] if isinstance(value, str) else ""


_HEADING = "heading:"
_DETAIL = "detail:"


def _goal_fact(row: GoalRow, part: str) -> OfferedFact:
    # A title in the first packet and a deliberately opened note are separate
    # permissions. Keep the exact old shape for previously retained full cards.
    heading = part == _HEADING
    note = (row.note or "").strip() if part else _clip(row.note, 120)
    return OfferedFact(
        part + row.id, row.actor_id, "仍在意的目标",
        source_timestamp(row.created_at if part else row.updated_at),
        text=row.title.strip() if part else _clip(row.title, 100),
        explanation="" if heading else note,
        observed_at=row.updated_at,
    )


async def readable_goal_notes(
    db: AsyncSession, request: ObserveRequest, observation: Observation,
) -> dict[str, ObservedFact]:
    """Offer notes only behind headings actually visible in this gap."""
    if request.mode != "solitude" or request.audience != "actor" or request.subject_id:
        return {}
    heads = {item.fact.key.removeprefix(_HEADING): item for item in observation.facts
             if item.source == "goals" and item.fact.key.startswith(_HEADING) and item.fact.status == "known"}
    if not heads:
        return {}
    result: dict[str, ObservedFact] = {}
    for goal in await MaterialReader(db, request).goals(frozenset(heads)):
        base = heads[goal.id]
        if not (goal.note or "").strip() or _goal_fact(goal, _HEADING) != base.fact:
            continue
        detail = _goal_fact(goal, _DETAIL)
        if detail.readable(request) and detail.at(request) == detail:
            result[f"g{len(result) + 1}"] = ObservedFact(base.alias, "goals", detail)
    return result


def _sources(db: AsyncSession, settings: Settings | None) -> dict[str, ObservationSource]:
    async def body(q: ObserveRequest) -> Iterable[OfferedFact]:
        reading = await MaterialReader(db, q).presence()
        if reading is None:
            return [OfferedFact(
                "presence", q.actor_id, "模拟身体", "missing",
                label="尚无已记录的身体观察", status="missing", volatile=True,
            )]
        descriptions = {
            "satiety": ("饱腹度", "启用进食模拟时的饱腹程度"),
            "water": ("水分余量", "启用饮水模拟时的模拟水分"),
            "load": ("社交负担", "角色当前的模拟社交负荷"),
        }
        sample = q.now.astimezone(ZoneInfo(q.timezone))
        values = {**reading.meters, "load": reading.status.social_load}
        facts = [OfferedFact(
            key, q.actor_id, "模拟身体", str(reading.revision), label=label, value=values[key],
            unit="/100", explanation=meaning, volatile=True, sampled_at=sample,
        ) for key, (label, meaning) in descriptions.items() if key in values]
        if q.mode == "activity" and q.body_supplied:
            # The slot decision already carries Body.view (including mode and events).
            # Keep only the additional measurement before allocating the observation budget.
            return [fact for fact in facts if fact.key == "load"]
        sleep = await rest(db, q.actor_id, q.now)
        facts.append(OfferedFact(
            "rest", q.actor_id, "模拟身体", str(reading.revision),
            label="当前作息状态", value=sleep.mode, volatile=True, sampled_at=sample,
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
            change_revision=f"{source_timestamp(row.updated_at)}:{row.emotion}:{row.intensity}:{row.decay_per_hour}",
        )

    async def affect(q: ObserveRequest, keys: frozenset[str] | None = None) -> Iterable[OfferedFact]:
        # Read the current permitted original. Reproduce the earlier numeric sample
        # only if that exact row/revision is still available; time alone is not erasure.
        legacy = keys == frozenset({"global_affect"}) and q.binding_time is None
        at = q.binding_time or q.now.astimezone(ZoneInfo(q.timezone))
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
        reading = MaterialReader(db, q).living_state(settings.data_dir)
        if reading is None:
            return []
        return [OfferedFact(
            "last_self_assessment", q.actor_id, "角色状态", reading.revision, text=reading.text,
            retained_revision=reading.retained_revision,
        )]

    async def goals(q: ObserveRequest, keys: frozenset[str] | None = None) -> Iterable[OfferedFact]:
        if keys is not None and q.mode == "solitude":
            ids = frozenset(k.removeprefix(_HEADING).removeprefix(_DETAIL) for k in keys)
            rows = await MaterialReader(db, q).goals(ids)
            return [_goal_fact(row, part) for row in rows for part in ("", _HEADING, _DETAIL)
                    if part + row.id in keys and row.title.strip()]
        rows = await MaterialReader(db, q).goals(keys)
        headings = q.mode == "solitude" and settings and settings.life_motives_enabled and settings.autonomous_life_enabled
        return [_goal_fact(row, _HEADING if headings else "") for row in rows if row.title.strip()]

    def plan_caption(row: ActivityRow) -> str:
        if schedule_choice(row) == "simulate" and row.simulation_action and row.simulation_action != "固定安排":
            return f"原计划标题（不代表成果）「{row.simulation_action}」"
        return ""

    async def actual(q: ObserveRequest, keys: frozenset[str] | None = None) -> Iterable[OfferedFact]:
        records = await MaterialReader(db, q).timeline(keys)
        items: list[OfferedFact] = [
            OfferedFact(
                exp.key, q.actor_id, f"有证据的经过（{exp.origin}）", exp.revision,
                text=_clip(exp.summary, 130), observed_at=exp.occurred_at,
                visibility="public" if exp.visibility == "public" else "actor_private",
            )
            for exp in records.experiences if _clip(exp.summary, 130)
        ]
        if q.audience == "recipient" or q.mode == "work":
            return items
        visibility = ("public", "actor_private")
        busy_query = select(ActivityRow).where(
            ActivityRow.actor_id == q.actor_id, ActivityRow.state == "running",
            ActivityRow.visibility.in_(visibility), ActivityRow.started_at <= q.now,
        ).order_by(ActivityRow.started_at.desc(), ActivityRow.id)
        if keys is not None:
            busy_query = busy_query.where(ActivityRow.id.in_(keys))
        for busy in await db.scalars(busy_query):
            # Do not project arbitrary checkpoint keys (tool inputs, credentials or private content).
            outcome = schedule_outcome(busy)
            if outcome not in {None, "simulating"} or not await source_current(db, busy, now=q.now):
                continue
            if outcome == "simulating" and schedule_choice(busy) == "body":
                # A confirmed action is a past observation, even while the step is open.
                # It neither requires a live scene nor displaces the actual foreground.
                at = busy.simulation_observed_at
                if at and at <= q.now and simulation_label(busy):
                    items.append(OfferedFact(
                        busy.id, q.actor_id, "已记录的模拟动作", source_timestamp(busy.updated_at),
                        text=simulation_text(busy, ended=False), observed_at=at,
                    ))
                continue
            original = _clip(busy.simulation_action, 100) or f"正在进行{busy.kind}"
            if outcome == "simulating":
                scene = await PresenceService(db, actor_id=q.actor_id).scene(now=q.now)
                if (scene.expired or scene.activity_id != busy.id or not scene.committed_at or not scene.valid_until
                        or not scene.committed_at <= q.now < scene.valid_until):
                    continue
                description = simulation_text(busy, ended=False)
            else:
                description = original
            items.append(OfferedFact(
                busy.id, q.actor_id, f"实际进行状态（{busy.origin}）", source_timestamp(busy.updated_at),
                text=description, required=True,
                observed_at=busy.started_at,
                explanation=plan_caption(busy) if outcome == "simulating" else "",
                previous_text=original if outcome == "simulating" else None,
            ))
            if keys is None:
                break
        simulated_q = select(ActivityRow).where(
            ActivityRow.actor_id == q.actor_id, ActivityRow.origin == "simulated",
            ActivityRow.state == "completed", ActivityRow.visibility.in_(visibility),
            ActivityRow.ended_at <= q.now,
            ActivityRow.simulation_observed_at.is_not(None),
        ).order_by(ActivityRow.ended_at.desc(), ActivityRow.id)
        if keys is None:
            simulated_q = simulated_q.where(ActivityRow.ended_at >= q.now - timedelta(days=3))
        else:
            simulated_q = simulated_q.where(ActivityRow.id.in_(keys))
        simulated_count = 0
        for activity in await db.scalars(simulated_q):
            kind, summary = displayed_evidence(activity)
            if (
                kind is not EvidenceKind.simulated_outcome or not summary
                or schedule_outcome(activity) not in {None, "simulated"}
                or not await source_current(db, activity, now=q.now)
            ):
                continue
            _, original = parse_completion_evidence(activity.completion_evidence)
            caption = plan_caption(activity) if activity.schedule_segment_id else ""
            items.append(OfferedFact(
                activity.id, q.actor_id, "已记录的模拟活动，不是现实动作", source_timestamp(activity.updated_at),
                text=_clip(summary, 120), observed_at=activity.ended_at,
                explanation=caption,
                previous_text=_clip(original, 120) if original != summary or caption else None,
            ))
            # A coalesced meal must not displace another result and appear to change the day.
            if activity.id not in q.merged_activities:
                simulated_count += 1
            if keys is None and simulated_count >= 3:
                break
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
    register_agenda_source("work_progress", progress_source)
    register_agenda_source("life_motive", motive_source)
    _installed = True


async def page_planning_scope(
    db: AsyncSession, actor: str, requester: str, now: datetime,
) -> PagePlanningScope | None:
    """Check the initiating account and the same body episode on both sides of the model call."""
    from ling.domains.agenda.observation_sources import autonomous_life_epoch
    from ling.infra.models import User
    from ling.settings.user_preferences import owner_subject_id

    async def owner(*, lock: bool) -> str | None:
        query = select(User.subject_id, User.role).where(
            User.id == requester, User.disabled.is_(False), User.must_change_password.is_(False),
        )
        account = (await db.execute(query.with_for_update(read=True) if lock else query)).one_or_none()
        if account and (account.role == "owner" or account.subject_id == await owner_subject_id(db)):
            return str(account.subject_id)
        return None

    subject = await owner(lock=False)
    epoch = await autonomous_life_epoch(db, actor)
    if not subject or epoch is None:
        return None
    initial = await rest(db, actor, now)

    async def current(moment: datetime) -> bool:
        return (
            await autonomous_life_epoch(db, actor, lock=True) == epoch
            and await owner(lock=True) == subject
            and await rest(db, actor, moment) == initial
        )

    return PagePlanningScope(initial.until or now, current)
