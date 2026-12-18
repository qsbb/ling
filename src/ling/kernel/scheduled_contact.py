"""Tie private contact opportunities to committed, still-current schedule slots."""

from __future__ import annotations

import hashlib
import json
from dataclasses import dataclass
from datetime import date, datetime, timedelta
from typing import TYPE_CHECKING, Any

from sqlalchemy import and_, func, or_, select
from sqlalchemy.ext.asyncio import AsyncSession

from ling.config import get_settings
from ling.domains.agenda.calendar import CALENDAR_SOURCE
from ling.domains.agenda.contacts import (
    CONTACT_PLAN_REF,
    CUES,
    Contact,
    PlanningContext,
    PlanningReader,
    contact_cue,
)
from ling.domains.agenda.contacts import edit_planned_window as edit_planned_window
from ling.domains.agenda.intents import IntentService
from ling.domains.agenda.timeline import (
    load_commitment_anchors,
    plan_day_for,
    resolve_plan_timezone,
)
from ling.domains.identity.service import IdentityService, normalize_display_name
from ling.domains.memory.experience import has_forward_preview
from ling.domains.memory.self_timeline import SelfTimelineService
from ling.domains.persona.service import active_persona_view
from ling.domains.proactive.binding import target_fingerprint
from ling.domains.proactive.draft import ActivityDraftInput
from ling.domains.proactive.service import ProactivityService
from ling.domains.proactive.sources import REASON_SCHEDULE_CONTACT
from ling.domains.relationship.preferences import share_pause
from ling.infra.memory_privacy import active_message, open_purge_exists
from ling.infra.models import (
    AgendaObservationControlRow,
    ConsentRule,
    DayPlanRow,
    MemorySourceForgetMarker,
    Message,
    NaturalPersonProfile,
    ProactiveOpportunity,
    RelationshipState,
    ScheduleSegmentRow,
    SessionPolicyRow,
    Subject,
    Window,
)
from ling.kernel.calendar_lineage import CalendarLineage
from ling.kernel.relationship_review import choice_notes
from ling.settings.service import (
    published_dialogue_policy,
    published_memory_policy,
)
from ling.settings.user_preferences import load_user_timezone

if TYPE_CHECKING:
    from ling.config import Settings


@dataclass(frozen=True)
class Recipient:
    subject: str
    window: str
    revision: int
    fingerprint: str


def _eligible(actor: str, now: datetime):
    return (
        select(Window, Subject, ConsentRule.revision, SessionPolicyRow.revision)
        .join(Subject, Subject.id == Window.subject_id)
        .join(ConsentRule, ConsentRule.subject_id == Subject.id)
        .outerjoin(SessionPolicyRow, SessionPolicyRow.subject_id == Subject.id)
        .where(
            Window.actor_id == actor, Window.visibility == "subject_private",
            Window.channel.in_(("web", "onebot", "qqbot")), Window.archived.is_(False),
            Window.contact_unavailable_reason.is_(None), Subject.merged_into.is_(None),
            ~open_purge_exists(Subject.id), SessionPolicyRow.mode.is_distinct_from("sealed"),
            ConsentRule.scope == "proactive_contact", ConsentRule.granted.is_(True),
            or_(ConsentRule.valid_until.is_(None), ConsentRule.valid_until > now),
        )
        .execution_options(populate_existing=True)
    )


def _recipient(window: Window, person: Subject, grant: int, policy: int | None) -> Recipient:
    # A forget or isolation change invalidates a previous day's choice too.
    parts = [target_fingerprint(window), window.platform_account_ref, person.forget_generation, policy]
    fingerprint = hashlib.sha256(json.dumps(parts).encode()).hexdigest()
    return Recipient(person.id, window.id, grant, fingerprint)


async def _owned(db: AsyncSession, window: Window) -> bool:
    return window.channel == "web" or await IdentityService(db).owns_private_window(window, window.subject_id)


async def _contacts(
    db: AsyncSession, actor: str, day: date, now: datetime, settings: Settings,
    *, subject_id: str | None = None,
) -> tuple[dict[str, dict[str, object]], dict[str, Recipient]]:
    # Rotate the bounded prompt when there are many eligible people. Affinity
    # is an input to the character's decision, never an admission threshold.
    query = _eligible(actor, now).add_columns(
        RelationshipState.familiarity, NaturalPersonProfile.actor_view,
    ).outerjoin(RelationshipState, and_(
        RelationshipState.actor_id == actor, RelationshipState.subject_id == Subject.id,
    )).outerjoin(NaturalPersonProfile, and_(
        NaturalPersonProfile.actor_id == actor, NaturalPersonProfile.subject_id == Subject.id,
    )).order_by(
        func.md5(Subject.id + day.isoformat()), Window.last_message_at.desc().nulls_last(), Window.id,
    )
    if subject_id is not None:
        query = query.where(Subject.id == subject_id)
    query = query.limit(64)
    cards: dict[str, dict[str, object]] = {}
    routes: dict[str, Recipient] = {}
    seen: set[str] = set()
    for window, person, grant, policy, familiarity, view in await db.execute(query):
        if person.id in seen or not await _owned(db, window):
            continue
        seen.add(person.id)
        if (await share_pause(db, person.id, now=now)).paused:
            continue
        alias = f"p{len(cards) + 1}"
        zone, _ = await load_user_timezone(db, subject_id=person.id, env=settings.user_timezone)
        card: dict[str, object] = {"时区": zone}
        if person.trust_level != "stranger":
            if name := normalize_display_name(person.display_name):
                card["称呼"] = name[:24]
            if familiarity is not None:
                card["熟悉"] = round(familiarity, 2)
            if isinstance(view, dict):
                if type(view.get("affinity")) is int:
                    card["我的好感"] = view["affinity"]
                for key, label in (("relationship", "关系"), ("impression", "我的印象")):
                    if isinstance(view.get(key), str) and view[key].strip():
                        card[label] = view[key][:36]
        if window.last_message_at:
            card["最近交谈"] = window.last_message_at.isoformat(timespec="minutes")
        last = (await db.execute(select(
            ProactiveOpportunity.state, ProactiveOpportunity.sent_at, ProactiveOpportunity.not_before,
        ).where(
            ProactiveOpportunity.actor_id == actor, ProactiveOpportunity.subject_id == person.id,
            ProactiveOpportunity.target_window_id == window.id,
            ProactiveOpportunity.reason_code == REASON_SCHEDULE_CONTACT,
            ProactiveOpportunity.created_at > now - timedelta(days=3),
        ).order_by(ProactiveOpportunity.created_at.desc()).limit(1))).first()
        if last:
            card["最近联系意向"] = [last.state, str(last.sent_at or last.not_before)]
        cards[alias] = card
        routes[alias] = _recipient(window, person, grant, policy)
        if len(cards) >= 8:
            break
    return cards, routes


async def _topics(db: AsyncSession, actor: str, day: date, now: datetime) -> dict[str, str]:
    """Allow a specific, open-ended subject without copying private planning notes.

    Only a reference is kept. A new revision, missing evidence or changed
    visibility withdraws the topic before either drafting or dispatch.
    """
    future = await IntentService(db, actor_id=actor).list_active(
        start_day=day, end_day=day + timedelta(days=7),
    )
    result: dict[str, str] = {}
    for plan in future:
        if (plan.visibility == "public" and plan.source_kind == "actor"
                and not plan.source_ref.startswith(f"{CALENDAR_SOURCE}:")):
            result[f"plan:{plan.intention_id}:{plan.revision}"] = (
                f"打算（{plan.state}，{plan.target_start_day}）{plan.title[:64]}"
            )
            if len(result) >= 3:
                break
    recent = await SelfTimelineService(db, actor_id=actor).library_records(
        allow_actor_private=False, since=now - timedelta(days=3), limit=3,
    )
    lineage = CalendarLineage(db, actor)
    for item, activity in recent:
        if item.occurred_at <= now and not await lineage.activity(activity):
            result[f"experience:{item.id}"] = f"近况（{item.origin}）{item.summary[:80]}"
    return result



async def _legacy_planning_situation(
    db: AsyncSession, actor: str, day: date, now: datetime, refining: bool, settings: Settings,
) -> tuple[dict[str, object], bool]:
    """Rollback path only: keep pre-observation behavior without enabling both planners."""
    from ling.domains.affect.service import AffectService
    from ling.domains.agenda.timeline import load_future_intents
    from ling.domains.goals.service import GoalsService
    from ling.domains.persona.living_state import LIVING_STATE_FILENAME, LivingStateStore
    from ling.domains.presence.body import rest
    from ling.domains.presence.service import PresenceService
    from ling.settings.service import published_life_policy

    presence = PresenceService(db, actor_id=actor, policy=await published_life_policy(db))
    info: dict[str, object] = {
        "模拟作息状态": (await rest(db, actor, now)).mode,
        "社交负担": (await presence.snapshot(now=now)).social_load,
    }
    if refining:
        info["模拟身体"] = await presence.planning(now)
    affect = await AffectService(db, actor_id=actor).current()
    if affect.intensity > 0:
        info["情绪"] = [affect.emotion, affect.intensity]
    try:
        state = LivingStateStore(settings.data_dir / LIVING_STATE_FILENAME).get(actor)
        if state:
            info["上次自评"] = [state.mood_label[:20], round(state.social_battery, 2)]
    except (OSError, ValueError, TypeError, KeyError, AttributeError):
        pass  # An unavailable optional self-assessment is not evidence of calm.
    if refining:
        persona = await active_persona_view(db)
        if persona:
            info["人设"] = persona.decision_context(purpose="agenda", audience="background", limit=100)
        future = await load_future_intents(db, actor_id=actor, plan_day=day, now=now)
        if future.items:
            info["未来意向"] = [[i.state, str(i.target_start_day), i.title] for i in future.items[:3]]
    goals = await GoalsService(db, actor_id=actor).list_goals(state="active")
    if goals:
        info["自己正在考虑的目标"] = [[g.title[:40], (g.note or "")[:40]] for g in goals[:3]]
    private = bool(goals or "上次自评" in info or "未来意向" in info or "情绪" in info)
    return info, private


def planning_reader(db: AsyncSession, actor: str, settings: Settings) -> PlanningReader:
    async def read(
        day: date, now: datetime, refining: bool, *, target_subject_id: str | None = None,
        scope_start: datetime | None = None, scope_end: datetime | None = None, target: str | None = None,
    ) -> PlanningContext:
        from ling.domains.agenda.observation_sources import agenda_contact_paused, observe_agenda
        from ling.domains.agenda.timeline import plan_day_window

        timezone, _ = await resolve_plan_timezone(db)
        start, end = plan_day_window(day, timezone)
        observation = await observe_agenda(
            db, actor_id=actor, mode="refine" if refining else "outline",
            now=now, timezone=timezone, scope_start=scope_start or start, scope_end=scope_end or end,
            subject_id=target_subject_id, target=target,
            settings=settings, budget=350 if refining else 650,
        ) if settings.agenda_observation_enabled else None
        if not settings.agenda_observation_enabled:
            info, private = await _legacy_planning_situation(db, actor, day, now, refining, settings)
        else:
            info = {}
            private = bool(observation and observation.private)
            if refining:
                persona = await active_persona_view(db)
                if persona:
                    info["人设"] = persona.decision_context(purpose="agenda", audience="background", limit=100)
                # The modern refine contract only changes subsegments, not contacts.
                return PlanningContext(info, has_private_state=private, observation=observation)
        dialogue = await published_dialogue_policy(db)
        if (
            not dialogue.proactive_delivery_enabled or dialogue.proactive_daily_limit <= 0
            or await agenda_contact_paused(db, actor)
        ):
            return PlanningContext(info, has_private_state=private, observation=observation)
        people, routes = await _contacts(db, actor, day, now, settings, subject_id=target_subject_id)
        if people:
            info["对方当地勿扰"] = [
                f"{h:02}:{m:02}" for h, m in (dialogue.quiet_start, dialogue.quiet_end)
            ]

        async def register(segment: ScheduleSegmentRow, choice: Contact) -> None:
            recipient = routes[choice.alias]
            await ProactivityService(db, actor_id=actor).propose(
                kind=REASON_SCHEDULE_CONTACT, reason_code=REASON_SCHEDULE_CONTACT,
                reason=choice.motive, visibility="actor_private",
                subject_id=recipient.subject, target_window_id=recipient.window,
                source_consent_revision=recipient.revision, source_target_fingerprint=recipient.fingerprint,
                source_event_id=f"segment:{segment.id}", dedupe_key=f"schedule_contact:{segment.id}",
                not_before=segment.start_at, best_until=segment.end_at,
            )

        async def register_window(
            start: datetime, end: datetime, choice: Contact, *, plan_id: str, revision: int,
        ) -> str | None:
            recipient = routes[choice.alias]
            plan = await db.scalar(select(DayPlanRow).where(
                DayPlanRow.id == plan_id, DayPlanRow.actor_id == actor,
            ).with_for_update().execution_options(populate_existing=True))
            if plan is None or plan.actor_id != actor or plan.revision != revision or end <= start:
                return None
            from ling.infra.agenda_source_refs import current_authored_references

            refs = sorted(set(choice.authored_refs))
            if refs and not set(refs) <= await current_authored_references(db, actor, now):
                return None
            # Reasons remain internal. Only a revalidated evidence reference can supply draft material.
            metadata = json.dumps(
                {"motive": choice.motive, "cue": choice.cue, "topic": choice.topic_ref, "facts": refs},
                ensure_ascii=False, separators=(",", ":"),
            )
            if len(metadata) > 1000:
                return None
            # This key names a proposal in one committed plan revision. Rescheduling
            # uses edit_planned_window, not a new proposal or text-based matching.
            proposal = hashlib.sha256(json.dumps([
                actor, plan_id, revision, recipient.subject, recipient.window,
                start.isoformat(), end.isoformat(), choice.topic_ref, *(refs or ()),
            ]).encode()).hexdigest()
            item = await ProactivityService(db, actor_id=actor).propose(
                kind=REASON_SCHEDULE_CONTACT, reason_code=REASON_SCHEDULE_CONTACT,
                reason=metadata, visibility="actor_private",
                subject_id=recipient.subject, target_window_id=recipient.window,
                source_consent_revision=recipient.revision,
                source_target_fingerprint=recipient.fingerprint,
                source_event_id=f"{CONTACT_PLAN_REF}{plan_id}",
                dedupe_key=f"schedule_contact:action:{proposal}",
                not_before=start, best_until=end,
            )
            return item.opportunity_id if item is not None else None

        topics = await _topics(db, actor, day, now) if people else {}
        aliases = {f"t{index}": topic for index, topic in enumerate(topics.items(), 1)}
        return PlanningContext(
            info, people, register, aliases, has_private_state=private,
            register_window=register_window if settings.agenda_observation_enabled else None, observation=observation,
        )

    return read


async def planned_target(
    db: AsyncSession, row: ProactiveOpportunity, now: datetime,
) -> tuple[Window, Subject] | None:
    result = (await db.execute(_eligible(row.actor_id, now).where(
        Window.id == row.target_window_id, Subject.id == row.subject_id,
    ))).one_or_none()
    if not result:
        return None
    window, person, grant, policy = result
    recipient = _recipient(window, person, grant, policy)
    if (grant != row.source_consent_revision or recipient.fingerprint != row.source_target_fingerprint
            or not await _owned(db, window)):
        return None
    return window, person


async def scheduled_input(
    db: AsyncSession, row: ProactiveOpportunity, now: datetime,
) -> ActivityDraftInput | None:
    """Rebuild the single-recipient context. Never forward a mixed-audience title or motive."""
    if (row.source_event_id or "").startswith(CONTACT_PLAN_REF):
        return await _window_input(db, row, now)
    prefix, _, segment_id = (row.source_event_id or "").partition(":")
    if prefix != "segment" or not segment_id or not row.not_before or not row.not_before <= now < row.expires_at:
        return None
    timezone, _ = await resolve_plan_timezone(db)
    segment = await db.scalar(select(ScheduleSegmentRow).join(
        DayPlanRow, DayPlanRow.id == ScheduleSegmentRow.plan_id,
    ).where(
        ScheduleSegmentRow.id == segment_id, ScheduleSegmentRow.actor_id == row.actor_id,
        DayPlanRow.actor_id == row.actor_id,
        DayPlanRow.plan_day == plan_day_for(now, timezone),
        ScheduleSegmentRow.status == "current", ScheduleSegmentRow.is_leaf.is_(True),
        ScheduleSegmentRow.visibility == "actor_private", ScheduleSegmentRow.kind == "social",
        ScheduleSegmentRow.start_at <= now, ScheduleSegmentRow.end_at == row.expires_at,
    ).execution_options(populate_existing=True))
    if segment is None or not (reference := contact_cue(segment)):
        return None
    cue, _, topic = reference.partition("#")
    if cue not in CUES:
        return None
    # A new confirmed appointment can land after planning, even during
    # drafting, before the next schedule revision gets a chance to run.
    anchors = await load_commitment_anchors(
        db, actor_id=row.actor_id, window_start=segment.start_at, window_end=segment.end_at,
    )
    if any(item.start_at <= now < item.end_at for item in anchors):
        return None
    target = await planned_target(db, row, now)
    if not target:
        return None
    window, person = target
    policy = await published_memory_policy(db)
    context: dict[str, object] = {"当时想聊": cue}
    latest = None
    if person.trust_level != "stranger" and policy.max_injected_memories > 0 and not policy.records_on_request:
        latest = await db.scalar(select(Message).where(
            Message.window_id == window.id, Message.role == "user", Message.sender_subject_id == person.id,
            Message.recovery_record_only.is_(False), active_message(),
            ~select(MemorySourceForgetMarker.message_id).where(MemorySourceForgetMarker.message_id == Message.id).exists(),
            Message.created_at >= now - timedelta(days=policy.max_retention_days), Message.created_at <= now,
        ).order_by(Message.sequence.desc()).limit(1).execution_options(populate_existing=True))
        if latest and not latest.context_sources and not await has_forward_preview(db, window, latest):
            context["对方上次说"] = latest.text[:240]
    # Existing stored windows keep their legacy response format, not the old
    # practice of giving a wording prompt the actor's private impressions.
    topics = await _topics(db, row.actor_id, plan_day_for(now, timezone), now)
    if topic:
        if topic not in topics:
            return None
        context["当时想谈的事情"] = topics[topic]
    elif topics:
        context["还可参考"] = list(topics.values())
    # A changed or forgotten source invalidates the draft before any delivery.
    digest = hashlib.sha256(json.dumps(context, sort_keys=True).encode()).hexdigest()
    refs = {
        "segment": segment_id, "message_id": latest.id if latest else None, "context": digest,
        "agenda_control": await _control_revision(db, row.actor_id),
    }
    return ActivityDraftInput(refs, context)


async def _control_revision(db: AsyncSession, actor_id: str) -> str:
    control = await db.get(AgendaObservationControlRow, actor_id, populate_existing=True)
    return str(control.revision) if control else "0"


def modern_contact_disabled(row: ProactiveOpportunity) -> bool:
    return (
        (row.source_event_id or "").startswith(CONTACT_PLAN_REF)
        and not get_settings().agenda_observation_enabled
    )


async def modern_contact_window_busy(
    db: AsyncSession, row: ProactiveOpportunity, now: datetime,
) -> bool:
    """A temporary commitment defers a modern window, without cancelling it."""
    if (
        not (row.source_event_id or "").startswith(CONTACT_PLAN_REF)
        or row.not_before is None
        or not row.not_before <= now < row.expires_at
    ):
        return False
    anchors = await load_commitment_anchors(
        db, actor_id=row.actor_id, window_start=now, window_end=row.expires_at,
    )
    return any(item.start_at <= now < item.end_at for item in anchors)


async def _window_input(
    db: AsyncSession, row: ProactiveOpportunity, now: datetime,
) -> ActivityDraftInput | None:
    from ling.domains.agenda.observation_sources import observe_agenda
    from ling.infra.agenda_source_refs import current_authored_references

    if (
        row.not_before is None or not row.not_before <= now < row.expires_at
        or row.delivery_operation_id is not None or row.delivery_state in {"uncertain", "sent", "delivered"}
        or row.acknowledged_message_id is not None
    ):
        return None
    plan_id = (row.source_event_id or "").removeprefix(CONTACT_PLAN_REF)
    plan = await db.get(DayPlanRow, plan_id, populate_existing=True)
    if plan is None or plan.actor_id != row.actor_id:
        return None
    target = await planned_target(db, row, now)
    if target is None:
        return None
    window, person = target
    timezone, _ = await load_user_timezone(db, subject_id=person.id, env=plan.timezone)
    try:
        metadata: Any = json.loads(row.reason)
    except ValueError:
        return None
    if (
        not isinstance(metadata, dict)
        or set(metadata) - {"motive", "cue", "topic", "facts"}
        or not isinstance(metadata.get("motive"), str)
        or not isinstance(metadata.get("cue"), str)
        or ("topic" not in metadata or metadata["topic"] is not None and not isinstance(metadata["topic"], str))
    ):
        return None
    refs = metadata.get("facts", [])
    if not isinstance(refs, list) or any(not isinstance(ref, str) for ref in refs):
        return None
    if refs and not set(refs) <= await current_authored_references(db, row.actor_id, now):
        return None
    topic_ref = metadata["topic"]
    topic = None
    if topic_ref:
        topic = (await _topics(db, row.actor_id, plan_day_for(now, plan.timezone), now)).get(topic_ref)
        if topic is None:
            return None
    args = dict(
        actor_id=row.actor_id, mode="contact", now=now, timezone=timezone,
        scope_start=row.not_before, scope_end=row.expires_at, subject_id=person.id,
        target=topic or metadata["cue"], budget=550, settings=get_settings(),
    )
    actor = await observe_agenda(db, **args, audience="actor")
    # Do not let a private selector supply text or a retrieval hint to the recipient stage.
    args["target"] = topic
    recipient = await observe_agenda(db, **args, audience="recipient")
    recipient_context: dict[str, object] = {
        "recipient": (normalize_display_name(person.display_name) or "")[:24] if person.trust_level != "stranger" else "",
        "topic": topic,
        "facts": recipient.model_facts(),
    }
    decision_context: dict[str, object] = {
        "mode": "contact", "target": "c1", "now": now.isoformat(), "timezone": timezone,
        "scope": [row.not_before.isoformat(), row.expires_at.isoformat()],
        "allowed": ["draft", "later", "pass"], "purpose": metadata["motive"],
        "facts": actor.model_facts(),
    }
    policy = await published_memory_policy(db)
    latest = None
    if person.trust_level != "stranger" and policy.max_injected_memories > 0 and not policy.records_on_request:
        latest = await db.scalar(select(Message).where(
            Message.window_id == window.id, Message.role == "user", Message.sender_subject_id == person.id,
            Message.recovery_record_only.is_(False), active_message(),
            ~select(MemorySourceForgetMarker.message_id).where(MemorySourceForgetMarker.message_id == Message.id).exists(),
            Message.created_at >= now - timedelta(days=policy.max_retention_days), Message.created_at <= now,
        ).order_by(Message.sequence.desc()).limit(1).execution_options(populate_existing=True))
        if latest and not latest.context_sources and not await has_forward_preview(db, window, latest):
            recipient_context["recent"] = latest.text[:240]
            decision_context["recent"] = latest.text[:240]
    notes, _ = await choice_notes(
        db, actor_id=row.actor_id, window_id=window.id, subject_id=person.id,
        persona_id=None, group_policy=None,
    )
    if notes:
        decision_context["relationship"] = notes
    # Bind the draft to the admitted material, excluding ephemeral display time.
    context_hash = hashlib.sha256(json.dumps(
        [recipient_context, actor.stamp, recipient.stamp], sort_keys=True, ensure_ascii=False,
    ).encode()).hexdigest()
    return ActivityDraftInput(
        {"action": row.id, "context": context_hash, "agenda_control": await _control_revision(db, row.actor_id)},
        recipient_context, decision_context=decision_context,
    )
