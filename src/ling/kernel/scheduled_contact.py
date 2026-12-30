"""Tie private contact opportunities to committed, still-current schedule slots."""

from __future__ import annotations

import hashlib
import json
import math
from collections.abc import Callable
from dataclasses import dataclass
from datetime import date, datetime, timedelta
from typing import TYPE_CHECKING, Any

from sqlalchemy import and_, func, or_, select
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import defer

from ling.config import get_settings
from ling.domains.agenda.calendar import CALENDAR_SOURCE
from ling.domains.agenda.contacts import (
    CONTACT_PLAN_REF,
    CUES,
    Contact,
    PlanningContext,
    PlanningReader,
    contact_cue,
    contact_need_alias,
)
from ling.domains.agenda.contacts import edit_planned_window as edit_planned_window
from ling.domains.agenda.intents import IntentService
from ling.domains.agenda.observation import Observation
from ling.domains.agenda.original_expression import (
    authorized_originals,
    invitation_need,
    opportunity_source,
    original_need,
    public_result_need,
    source_ref,
)
from ling.domains.agenda.timeline import (
    load_commitment_anchors,
    plan_day_for,
    refinement_persona,
    resolve_plan_timezone,
    resolve_zone,
)
from ling.domains.conversation.service import UNREAD_ATTENTION_STATES, _platform_unread
from ling.domains.identity.service import IdentityService, normalize_display_name
from ling.domains.memory.experience import has_forward_preview
from ling.domains.memory.self_timeline import SelfTimelineService
from ling.domains.persona.profile import render_entries, visible_entries
from ling.domains.persona.service import active_persona_view
from ling.domains.proactive.binding import target_fingerprint
from ling.domains.proactive.draft import PROFILE as PUBLIC_CONTACT_PROFILE
from ling.domains.proactive.draft import ActivityDraftInput, choose_public_contact
from ling.domains.proactive.service import ProactivityService, ShareDecision
from ling.domains.proactive.sources import REASON_SCHEDULE_CONTACT
from ling.domains.relationship.preferences import share_pause
from ling.infra.db import session_scope
from ling.infra.memory_privacy import active_message, open_purge_exists
from ling.infra.models import (
    AgendaObservationControlRow,
    AgendaOriginalExpressionRow,
    ConsentRule,
    DayPlanRow,
    IdempotencyKey,
    MemorySourceForgetMarker,
    Message,
    NaturalPersonProfile,
    ProactiveOpportunity,
    ScheduleIntentionRow,
    ScheduleSegmentRow,
    SessionPolicyRow,
    Subject,
    Window,
    WindowDialogueOverride,
)
from ling.infra.security import new_id
from ling.kernel.calendar_lineage import CalendarLineage
from ling.kernel.public_result_contact import public_result
from ling.kernel.relationship_review import choice_notes
from ling.models.router import RequestWithdrawn
from ling.settings.service import (
    published_dialogue_policy,
    published_memory_policy,
)
from ling.settings.user_preferences import load_user_timezone

if TYPE_CHECKING:
    from ling.config import Settings
    from ling.domains.agenda.observation import Audience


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


async def original_expression_recipient(
    db: AsyncSession, *, actor: str, window_id: str, subject_id: str, now: datetime,
) -> Recipient | None:
    match = (await db.execute(_eligible(actor, now).where(
        Window.id == window_id, Subject.id == subject_id,
    ))).one_or_none()
    if match is None:
        return None
    window, subject, grant, policy = match
    if not await _owned(db, window) or (await share_pause(db, subject.id, now=now)).paused:
        return None
    return _recipient(window, subject, grant, policy)


async def invitation_windows(db: AsyncSession, *, actor: str, subject: str, now: datetime, config, persona: str):
    """Resolve this owner's Web chats in one query. Web has no instance-level override."""
    from ling.settings.conversation_inheritance import resolve_conversation_settings

    query = _eligible(actor, now).add_columns(WindowDialogueOverride.overrides).outerjoin(
        WindowDialogueOverride, WindowDialogueOverride.window_id == Window.id,
    ).where(
        Subject.id == subject, Window.channel == "web", Window.recovery_owner_subject_id.is_(None),
    ).order_by(Window.updated_at.desc(), Window.id)
    return [
        window for window, _, _, _, overrides in await db.execute(query)
        if resolve_conversation_settings(config, session_overrides=overrides).persona_id.value == persona
    ]


async def _contact_rows(
    db: AsyncSession, query, order_key: str, now: datetime, *, limit: int,
) -> list[tuple[Window, Subject, int, int | None, Any]]:
    # One person can have more windows than a fetch batch, including old
    # receivers that no longer prove ownership. Limit people after verification.
    rows = await db.stream(query.order_by(
        func.md5(Subject.id + order_key), Window.last_message_at.desc().nulls_last(), Window.id,
    ).execution_options(yield_per=64))
    selected = []
    seen: set[str] = set()
    try:
        async for window, subject, grant, policy, extra in rows:
            if subject.id in seen or not await _owned(db, window):
                continue
            seen.add(subject.id)
            if (await share_pause(db, subject.id, now=now)).paused:
                continue
            selected.append((window, subject, grant, policy, extra))
            if len(selected) >= limit:
                break
    finally:
        await rows.close()
    return selected


async def _contacts(
    db: AsyncSession, actor: str, day: date, now: datetime, settings: Settings,
    *, subject_id: str | None = None,
) -> tuple[dict[str, dict[str, object]], dict[str, Recipient]]:
    # Contact permission and the author's own description are independent of legacy scores.
    query = _eligible(actor, now).add_columns(
        NaturalPersonProfile.actor_view,
    ).outerjoin(NaturalPersonProfile, and_(
        NaturalPersonProfile.actor_id == actor, NaturalPersonProfile.subject_id == Subject.id,
    ))
    if subject_id is not None:
        query = query.where(Subject.id == subject_id)
    cards: dict[str, dict[str, object]] = {}
    routes: dict[str, Recipient] = {}
    rows = await _contact_rows(db, query, day.isoformat(), now, limit=1 if subject_id else 8)
    for window, person, grant, policy, view in rows:
        alias = f"p{len(cards) + 1}"
        zone, _ = await load_user_timezone(db, subject_id=person.id, env=settings.user_timezone)
        card: dict[str, object] = {"时区": zone}
        if person.trust_level != "stranger":
            if name := normalize_display_name(person.display_name):
                card["称呼"] = name
            if isinstance(view, dict):
                if type(view.get("affinity")) is int:
                    card["用户设定的好感"] = view["affinity"]
                for key, label in (("relationship", "用户设定的关系"), ("impression", "用户补充的印象")):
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
                f"打算（{plan.state}，{plan.target_start_day}）{plan.title}"
            )
            if len(result) >= 3:
                break
    recent = await SelfTimelineService(db, actor_id=actor).library_records(
        allow_actor_private=False, since=now - timedelta(days=3), limit=3,
    )
    lineage = CalendarLineage(db, actor)
    for item, activity in recent:
        if item.occurred_at <= now and not await lineage.activity(activity):
            result[f"experience:{item.id}"] = f"近况（{item.origin}）{item.summary}"
    return result



def _not_forgotten():
    return ~select(MemorySourceForgetMarker.message_id).where(
        MemorySourceForgetMarker.message_id == Message.id,
    ).exists()


def _visible_inbound(window_id: str, subject_id: str, now: datetime):
    return (
        Message.window_id == window_id, Message.sender_subject_id == subject_id,
        Message.role == "user", Message.recovery_record_only.is_(False),
        Message.retracted_at.is_(None), Message.memory_hidden_at.is_(None),
        Message.recalled_at.is_(None), Message.state == "completed", Message.created_at <= now,
        _not_forgotten(),
    )


def _unread_inbound():
    return and_(Message.attention_state.in_(UNREAD_ATTENTION_STATES), Message.seen_at.is_(None))


def readable_contact_text():
    """Preserve old rows without attention metadata, never expose tracked unread text."""
    return and_(
        active_message(), Message.recovery_record_only.is_(False),
        or_(Message.attention_state.is_(None), ~_unread_inbound()),
        _not_forgotten(),
    )


async def _latest_contact_text(
    db: AsyncSession, window: Window, person: Subject, now: datetime, days: int,
) -> Message | None:
    return await db.scalar(select(Message).where(
        Message.window_id == window.id, Message.role == "user", Message.sender_subject_id == person.id,
        readable_contact_text(), Message.created_at >= now - timedelta(days=days), Message.created_at <= now,
    ).order_by(Message.sequence.desc()).limit(1).execution_options(populate_existing=True))


PUBLIC_CHOICE_SCOPE = "public-result-contact-choice"


def _choice_expired(ledger: IdempotencyKey, now: datetime) -> bool:
    # Old reservations used two minutes. A newly published policy cannot
    # retroactively shorten a live request or extend its source authorization.
    state, _, seconds = (ledger.result_ref or "").partition(":")
    if state != "choosing":
        return False
    lease = int(seconds) if seconds.isdigit() else 120
    return (now - ledger.created_at).total_seconds() >= lease


async def _public_contact_options(
    db: AsyncSession, actor: str, source_key: str, now: datetime,
) -> dict[str, tuple[Recipient, dict[str, object]]]:
    # Date limits only this hint, never eligibility. No message texts are read.
    prior = select(Message.id).where(
        Message.window_id == Window.id, Message.sender_subject_id == Subject.id,
        Message.role == "user", Message.recovery_record_only.is_(False),
        Message.retracted_at.is_(None), Message.memory_hidden_at.is_(None), Message.recalled_at.is_(None),
        Message.state == "completed", Message.created_at <= now, Message.created_at > now - timedelta(days=30),
        or_(Message.attention_state == "seen", Message.seen_at.is_not(None)),
    ).correlate(Window, Subject).exists()
    rows = await _contact_rows(db, _eligible(actor, now).add_columns(prior), source_key, now, limit=6)
    options: dict[str, tuple[Recipient, dict[str, object]]] = {}
    for window, subject, revision, policy, interacted in rows:
        card: dict[str, object] = {"近来在原私聊有过已见互动": bool(interacted)}
        if subject.trust_level != "stranger" and (name := normalize_display_name(subject.display_name)):
            card["称呼"] = name
        options[f"p{len(options) + 1}"] = (_recipient(window, subject, revision, policy), card)
    return options


async def _independent_contact_enabled(db: AsyncSession, settings: Settings) -> bool:
    from ling.domains.agenda.observation_sources import agenda_contact_paused

    if not (settings.autonomous_life_enabled and settings.agenda_observation_enabled):
        return False
    dialogue = await published_dialogue_policy(db)
    return (
        dialogue.proactive_delivery_enabled and dialogue.proactive_daily_limit > 0
        and not await agenda_contact_paused(db, settings.actor_id)
    )


def _independent_key(actor: str, route: Recipient | None, need: str) -> str:
    identity = [actor, "public_result", need] if route is None else [actor, route.subject, route.window, need, None]
    proposal = hashlib.sha256(json.dumps(identity).encode()).hexdigest()
    return f"schedule_contact:request:{proposal}"


async def register_independent_contact(
    db: AsyncSession, actor: str, route: Recipient, reference: str, t0: datetime, t1: datetime,
) -> str | None:
    public = public_result_need(reference)
    invitation = invitation_need(reference)
    need = public or invitation or original_need(reference)
    if not need or t0 >= t1:
        return None
    version, motive = 3, "考虑分享一段已有许可的本人原表达"
    if public:
        version, motive = 4, "考虑分享一个本人公开成果"
    elif invitation:
        version, motive = 5, "考虑邀请对方读自己的定稿、聊聊想法。也可以留给自己或稍后再想"
    try:
        async with db.begin_nested():
            item = await ProactivityService(db, actor_id=actor).propose(
                kind=REASON_SCHEDULE_CONTACT, reason_code=REASON_SCHEDULE_CONTACT,
                reason=json.dumps({
                    "v": version, "need": need, "purpose": None, "facts": [], "cue": "分享",
                    "motive": motive,
                    "topic": reference,
                }, ensure_ascii=False),
                visibility="actor_private", subject_id=route.subject, target_window_id=route.window,
                source_consent_revision=route.revision, source_target_fingerprint=route.fingerprint,
                source_event_id=f"{CONTACT_PLAN_REF}independent-release",
                dedupe_key=_independent_key(actor, None if public else route, need), not_before=t0, best_until=t1,
            )
            return item.opportunity_id if item is not None else None
    except IntegrityError as exc:
        cause = getattr(exc.orig, "__cause__", None)
        constraint = (
            getattr(exc.orig, "constraint_name", None)
            or getattr(getattr(exc.orig, "diag", None), "constraint_name", None)
            or getattr(cause, "constraint_name", None)
        )
        if constraint != "ux_proactive_dedupe":
            raise
        return None


async def _public_choice_persona(db: AsyncSession) -> tuple[str | None, str]:
    # A selection across recipients may use only this role's shared
    # decision material. Private fields and wording examples cannot select someone.
    persona = await active_persona_view(db)
    if not persona:
        return None, ""
    return persona.persona_id, render_entries(visible_entries(
        persona.profile, purpose="proactive", audience="group", decision=True,
    ))


async def select_public_contact_for_sweep(
    *, settings: Settings, clock: Callable[[], datetime], router, config_reader,
) -> str | None:
    """One current selection per public result, only for multiple eligible recipients."""
    if not (settings.autonomous_life_enabled and settings.agenda_observation_enabled and router is not None):
        return None
    now = clock()
    actor = settings.actor_id
    async with session_scope() as db:
        if not await _independent_contact_enabled(db, settings):
            return None
        result = await public_result(db, actor, now)
        if result is None or not (need := public_result_need(result.reference)):
            return None
        key = _independent_key(actor, None, need)
        if await db.scalar(select(ProactiveOpportunity.id).where(ProactiveOpportunity.dedupe_key == key)):
            return None
        ledger = await db.scalar(select(IdempotencyKey).where(
            IdempotencyKey.scope == PUBLIC_CHOICE_SCOPE, IdempotencyKey.key == key,
        ).with_for_update())
        if ledger is not None and ledger.result_ref != "choice_changed":
            return None
        options = await _public_contact_options(db, actor, need, now)
        if len(options) < 2:
            return None
        try:
            config = await config_reader(db).effective()
        except Exception:  # noqa: BLE001 - unavailable config is not a refusal
            return None
        persona = await _public_choice_persona(db)
        duration = config.model_lease(PUBLIC_CONTACT_PROFILE)
        reservation = f"choosing:{math.ceil(duration.total_seconds())}"
        if ledger is None:
            claim = new_id("idem")
            acquired = await db.scalar(insert(IdempotencyKey).values(
                id=claim, scope=PUBLIC_CHOICE_SCOPE, key=key, result_ref=reservation, created_at=now,
            ).on_conflict_do_nothing(index_elements=["scope", "key"]).returning(IdempotencyKey.id))
            if not acquired:
                return None
        else:
            claim = ledger.id
            ledger.result_ref, ledger.created_at = reservation, now

    inputs_changed = False

    async def recheck() -> None:
        nonlocal inputs_changed
        async with session_scope() as current:
            moment = clock()
            inputs_changed = (
                persona != await _public_choice_persona(current)
                or options != await _public_contact_options(current, actor, need, moment)
            )
            if (inputs_changed or not await _independent_contact_enabled(current, settings)
                    or not await public_result(current, actor, moment, reference=result.reference)):
                raise RequestWithdrawn

    selection = await choose_public_contact(
        source_key=claim, material=result.text, persona=persona[1], router=router, config=config,
        recipients={alias: card for alias, (_, card) in options.items()}, recheck_authorization=recheck,
    )
    async with session_scope() as db:
        ledger = await db.get(IdempotencyKey, claim, populate_existing=True, with_for_update=True)
        if ledger is None or ledger.result_ref != reservation:
            return None
        if inputs_changed or persona != await _public_choice_persona(db):
            # No action exists yet. Keep the multi-recipient reservation:
            # only the current role may choose, never an arbitrary fallback.
            ledger.result_ref = "choice_changed"
            return None
        if selection not in options:
            ledger.result_ref = "pass" if selection == "pass" else "model_unavailable_or_invalid"
            return None
        route = options[selection][0]
        now = clock()
        if (
            not await _independent_contact_enabled(db, settings)
            or route != await original_expression_recipient(
                db, actor=actor, window_id=route.window, subject_id=route.subject, now=now,
            )
            or not await public_result(db, actor, now, reference=result.reference, lock=True)
        ):
            ledger.result_ref = "source_or_recipient_changed"
            return None
        action_id = await register_independent_contact(db, actor, route, result.reference, now, result.expires_at)
        ledger.result_ref = "selected" if action_id else "already_claimed"
        return action_id


async def collect_independent_contact_opportunities(
    db: AsyncSession, *, settings: Settings, now: datetime,
) -> bool:
    """Put independently eligible material in the existing *optional* contact queue.

    This runs on the existing scheduled contact sweep, before the clean model
    choice. A mixed day-outline response cannot start, stop, or time this step.
    Neither source approval nor the candidate itself grants actual delivery.
    Return True only when there is an unclaimed result needing model selection.
    """
    if not await _independent_contact_enabled(db, settings):
        return False
    actor = settings.actor_id

    grants = await db.scalars(select(AgendaOriginalExpressionRow).options(
        defer(AgendaOriginalExpressionRow.approved_text),
    ).where(
        AgendaOriginalExpressionRow.actor_id == actor, AgendaOriginalExpressionRow.revoked_at.is_(None),
        AgendaOriginalExpressionRow.starts_at <= now, AgendaOriginalExpressionRow.expires_at > now,
    ).order_by(AgendaOriginalExpressionRow.expires_at, AgendaOriginalExpressionRow.id).limit(32))
    # The approval endpoint permits at most 32 live grants. Skip registered
    # requests in one read, without loading their text or locking each source.
    requests = []
    for grant in grants:
        reference = source_ref(grant)
        if need := original_need(reference):
            target = Recipient(grant.subject_id, grant.window_id, grant.consent_revision, grant.target_fingerprint)
            requests.append((_independent_key(actor, target, need), grant, reference))
    registered = set(await db.scalars(select(ProactiveOpportunity.dedupe_key).where(
        ProactiveOpportunity.dedupe_key.in_([key for key, _, _ in requests]),
    ))) if requests else set()
    for key, grant, reference in requests:
        if key in registered:
            continue
        route = await original_expression_recipient(
            db, actor=actor, window_id=grant.window_id, subject_id=grant.subject_id, now=now,
        )
        if route and await authorized_originals(
            db, actor_id=actor, window_id=route.window, subject_id=route.subject,
            consent_revision=route.revision, target_fingerprint=route.fingerprint, now=now, reference=reference,
            window_start=grant.starts_at, window_end=grant.expires_at, exact_interval=True, lock=True,
        ):
            await register_independent_contact(db, actor, route, reference, grant.starts_at, grant.expires_at)

    result = await public_result(db, actor, now)
    if result is None or not (need := public_result_need(result.reference)):
        return False
    chosen_key = _independent_key(actor, None, need)
    ledger = await db.scalar(select(IdempotencyKey).where(
        IdempotencyKey.scope == PUBLIC_CHOICE_SCOPE, IdempotencyKey.key == chosen_key,
    ).with_for_update())
    if ledger is not None:
        if _choice_expired(ledger, now):
            ledger.result_ref = "interrupted"
        return ledger.result_ref == "choice_changed"  # never fall back to a single default recipient
    if await db.scalar(select(ProactiveOpportunity.id).where(ProactiveOpportunity.dedupe_key == chosen_key)):
        return False
    options = await _public_contact_options(db, actor, need, now)
    if len(options) > 1:
        return True
    if len(options) != 1 or not await public_result(db, actor, now, reference=result.reference, lock=True):
        return False
    (route, _), = options.values()
    # The same atomic reservation governs the single and multi-object branches.
    claimed = await db.scalar(insert(IdempotencyKey).values(
        id=new_id("idem"), scope=PUBLIC_CHOICE_SCOPE, key=chosen_key, result_ref="single", created_at=now,
    ).on_conflict_do_nothing(index_elements=["scope", "key"]).returning(IdempotencyKey.id))
    if claimed:
        await register_independent_contact(db, actor, route, result.reference, now, result.expires_at)
    return False


def _seen_carrier(window_id: str, subject_id: str, now: datetime):
    return select(Message).where(
        *_visible_inbound(window_id, subject_id, now),
        or_(Message.seen_at <= now, and_(Message.seen_at.is_(None), Message.attention_state == "seen")),
    ).execution_options(populate_existing=True)


def _message_topic(message: Message) -> str:
    material = json.dumps([message.window_id, message.sender_subject_id, message.sequence, message.text])
    revision = hashlib.sha256(material.encode()).hexdigest()
    return f"message:{message.id}:{revision}"


async def _scoped_topics(
    db: AsyncSession, window: Window, subject: Subject, now: datetime, *,
    reference: str | None = None, after: Message | None = None,
) -> dict[str, Message]:
    # The independently available basis must already be known in this exact private
    # conversation. Mere actor intent or public-looking paraphrase is not an invitation.
    policy = await published_memory_policy(db)
    if subject.trust_level == "stranger" or policy.max_injected_memories <= 0 or policy.records_on_request:
        return {}
    query = _seen_carrier(window.id, subject.id, now).where(
        Message.created_at >= now - timedelta(days=policy.max_retention_days),
    )
    if reference is not None:
        kind, _, rest = reference.partition(":")
        source_id, sep, _ = rest.partition(":")
        if kind != "message" or not sep or not source_id:
            return {}
        query = query.where(Message.id == source_id)
    if after is not None:
        query = query.where(Message.sequence > after.sequence)
    limit = policy.max_injected_memories - int(after is not None)
    if not limit:
        return {}
    known = await db.scalars(query.order_by(Message.sequence.desc()).limit(limit))
    result = {}
    for item in known:
        if (
            not item.text.strip() or item.context_sources
            or item.attachments_json or item.attachment_display or item.audio_asset_id
            or item.reply_to_message_id or await has_forward_preview(db, window, item)
        ):
            continue
        token = _message_topic(item)
        if reference is None or token == reference:
            result[token] = item
    return result


def _life_request(row: ProactiveOpportunity) -> bool:
    return (
        (row.source_event_id or "").startswith(CONTACT_PLAN_REF)
        and (row.dedupe_key or "").startswith("schedule_contact:request:")
    )


async def _inbound_version(db: AsyncSession, row: ProactiveOpportunity, now: datetime) -> tuple[int, bool]:
    # Only metadata, never an unread text column (nor an ORM Message object).
    query = select(
        func.coalesce(func.max(Message.sequence), 0),
        # Opening the conversation clears missed notifications. The stricter
        # readable_contact_text predicate still keeps unseen words out of prompts.
        func.count().filter(_platform_unread()),
    ).select_from(Message).join(Window, Window.id == Message.window_id).where(
        *_visible_inbound(row.target_window_id or "", row.subject_id or "", now),
    )
    sequence, unread = (await db.execute(query)).one()
    return int(sequence), bool(unread)


async def scheduled_contact_has_unread(
    db: AsyncSession, row: ProactiveOpportunity, now: datetime,
) -> bool:
    return (
        row.reason_code == REASON_SCHEDULE_CONTACT and row.not_before is not None
        and row.not_before <= now < row.expires_at and (await _inbound_version(db, row, now))[1]
    )


async def _purpose_revision(db: AsyncSession, actor: str, reference: str | None) -> int | None:
    if not reference:
        return None
    return await db.scalar(select(ScheduleIntentionRow.revision).where(
        ScheduleIntentionRow.id == reference, ScheduleIntentionRow.actor_id == actor,
        ScheduleIntentionRow.state.in_(("planned", "confirmed", "proposed")),
    ))


async def _same_live_request(
    db: AsyncSession, *, key: str, actor: str, recipient: Recipient, now: datetime,
) -> ProactiveOpportunity | None:
    return await db.scalar(select(ProactiveOpportunity).where(
        ProactiveOpportunity.dedupe_key == key, ProactiveOpportunity.actor_id == actor,
        ProactiveOpportunity.subject_id == recipient.subject, ProactiveOpportunity.target_window_id == recipient.window,
        ProactiveOpportunity.reason_code == REASON_SCHEDULE_CONTACT,
        ProactiveOpportunity.state.in_(("candidate", "bound_candidate", "dispatching")),
        ProactiveOpportunity.expires_at > now,
        ProactiveOpportunity.source_consent_revision == recipient.revision,
        ProactiveOpportunity.source_target_fingerprint == recipient.fingerprint,
    ))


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
            info["角色状态"] = state.observation()
    except (OSError, ValueError, TypeError, KeyError, AttributeError):
        pass  # An unavailable state projection is not evidence of calm.
    if refining:
        future = await load_future_intents(db, actor_id=actor, plan_day=day, now=now)
        if future.items:
            info["未来意向"] = [[i.state, str(i.target_start_day), i.title] for i in future.items[:3]]
    goals = await GoalsService(db, actor_id=actor).list_goals(state="active")
    if goals:
        info["自己正在考虑的目标"] = [[g.title[:40], (g.note or "")[:40]] for g in goals[:3]]
    private = bool(goals or "角色状态" in info or "未来意向" in info or "情绪" in info)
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
            settings=settings, budget=None,
        ) if settings.agenda_observation_enabled else None
        if not settings.agenda_observation_enabled:
            info, private = await _legacy_planning_situation(db, actor, day, now, refining, settings)
        else:
            info = {}
            private = bool(observation and observation.private)
        if refining:
            if snapshot := await refinement_persona(db, actor_id=actor, now=now):
                info["人设"] = snapshot
            if settings.agenda_observation_enabled:
                # The modern refine contract only changes subsegments, not contacts.
                return PlanningContext(info, has_private_state=private, observation=observation)
        strict = settings.agenda_observation_enabled and settings.autonomous_life_enabled
        dialogue = await published_dialogue_policy(db)
        if (
            not dialogue.proactive_delivery_enabled or dialogue.proactive_daily_limit <= 0
            or await agenda_contact_paused(db, actor)
        ):
            return PlanningContext(info, has_private_state=private, observation=observation, strict_contact=strict)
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
            if refs and not set(refs) <= await current_authored_references(db, actor, now, refs):
                return None
            # Keep the same request across plan revisions/days and changed time windows.
            # A different proved need or intended purpose is independent, even in the same chat.
            payload: dict[str, object] = {
                "motive": choice.motive, "cue": choice.cue, "topic": choice.topic_ref, "facts": refs,
            }
            if strict:
                if not choice.need_ref or not choice.topic_ref:
                    return None
                # Only a same-window already-discussed topic can come out of
                # the mixed planner. New releases never enter this capability.
                window = await db.get(Window, recipient.window, populate_existing=True)
                person = await db.get(Subject, recipient.subject, populate_existing=True)
                if window is None or person is None or not await _scoped_topics(
                    db, window, person, now, reference=choice.topic_ref,
                ):
                    return None
                payload.update(v=2, need=choice.need_ref, purpose=choice.purpose_ref)
                identity = [actor, recipient.subject, recipient.window, choice.need_ref, choice.purpose_ref]
                proposal = hashlib.sha256(json.dumps(identity).encode()).hexdigest()
                key = f"schedule_contact:request:{proposal}"
                if choice.purpose_ref and await _purpose_revision(db, actor, choice.purpose_ref) is None:
                    return None
                existing = await _same_live_request(db, key=key, actor=actor, recipient=recipient, now=now)
                if existing is not None:
                    return existing.id
            else:
                proposal = hashlib.sha256(json.dumps([
                    actor, plan_id, revision, recipient.subject, recipient.window,
                    start.isoformat(), end.isoformat(), choice.topic_ref, *(refs or ()),
                ]).encode()).hexdigest()
                key = f"schedule_contact:action:{proposal}"
            metadata = json.dumps(payload, ensure_ascii=False, separators=(",", ":"))

            async def propose():
                return await ProactivityService(db, actor_id=actor).propose(
                    kind=REASON_SCHEDULE_CONTACT, reason_code=REASON_SCHEDULE_CONTACT,
                    reason=metadata, visibility="actor_private",
                    subject_id=recipient.subject, target_window_id=recipient.window,
                    source_consent_revision=recipient.revision,
                    source_target_fingerprint=recipient.fingerprint,
                    source_event_id=f"{CONTACT_PLAN_REF}{plan_id}",
                    dedupe_key=key, not_before=start, best_until=end,
                )

            if not strict:
                item = await propose()
                return item.opportunity_id if item is not None else None
            try:
                # Adjacent days lock different plan rows. Let the shared unique index
                # serialize the same request without cancelling the rest of a losing plan.
                async with db.begin_nested():
                    item = await propose()
            except IntegrityError as exc:
                cause = getattr(exc.orig, "__cause__", None)
                constraint = (
                    getattr(exc.orig, "constraint_name", None)
                    or getattr(getattr(exc.orig, "diag", None), "constraint_name", None)
                    or getattr(cause, "constraint_name", None)
                )
                if constraint != "ux_proactive_dedupe":
                    raise
                item = None
            if item is not None:
                return item.opportunity_id
            existing = await _same_live_request(db, key=key, actor=actor, recipient=recipient, now=now)
            return existing.id if existing is not None else None

        scoped: dict[str, str] = {}
        times: dict[str, str] = {}
        if strict:
            zone = resolve_zone(timezone)
            aliases: dict[str, tuple[str, str]] = {}
            for alias, allowed in routes.items():
                window = await db.get(Window, allowed.window)
                person = await db.get(Subject, allowed.subject)
                if window is None or person is None:
                    continue
                for token, message in (await _scoped_topics(db, window, person, now)).items():
                    name = f"t{len(aliases) + 1}"
                    aliases[name] = (token, message.text)
                    scoped[name] = alias
                    times[name] = message.created_at.astimezone(zone).isoformat()
        else:
            topics = await _topics(db, actor, day, now) if people else {}
            aliases = {f"t{index}": topic for index, topic in enumerate(topics.items(), 1)}
        return PlanningContext(
            info, people, None if strict else register, aliases, has_private_state=private,
            register_window=register_window if settings.agenda_observation_enabled else None, observation=observation,
            strict_contact=strict, scoped_topics=scoped, topic_times=times,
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


async def original_contact_basis_available(
    db: AsyncSession, opportunity: ProactiveOpportunity, now: datetime,
) -> bool:
    reference = opportunity_source(opportunity)
    if reference is None:
        return True
    if invitation_need(reference):
        from ling.kernel.work.invitation import authorized

        return await authorized(db, get_settings(), opportunity, now) is not None
    target = await planned_target(db, opportunity, now)
    if target is None or opportunity.not_before is None:
        return False
    if public_result_need(reference):
        result = await public_result(db, opportunity.actor_id, now, reference=reference)
        return bool(result and opportunity.expires_at <= result.expires_at)
    return bool(await authorized_originals(
        db, actor_id=opportunity.actor_id, window_id=opportunity.target_window_id or "",
        subject_id=opportunity.subject_id, consent_revision=opportunity.source_consent_revision or 0,
        target_fingerprint=opportunity.source_target_fingerprint or "", now=now, reference=reference,
        window_start=opportunity.not_before, window_end=opportunity.expires_at, exact_interval=True,
    ))


async def scheduled_input(
    db: AsyncSession, row: ProactiveOpportunity, now: datetime,
) -> ActivityDraftInput | ShareDecision | None:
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
        latest = await _latest_contact_text(db, window, person, now, policy.max_retention_days)
        if latest and not latest.context_sources and not await has_forward_preview(db, window, latest):
            context["对方上次说"] = latest.text
            context["当时"] = latest.created_at.isoformat()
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
    from ling.kernel.relationship_setting import background

    setting = await background(db, actor_id=row.actor_id, window_id=window.id, subject_id=person.id, group=False)
    if setting:
        context["作者设定"] = setting.text
    digest = hashlib.sha256(json.dumps(
        [context, setting.source] if setting else context, sort_keys=True,
    ).encode()).hexdigest()
    refs = {
        "segment": segment_id, "message_id": latest.id if latest else None, "context": digest,
        "agenda_control": await _control_revision(db, row.actor_id),
    }
    if setting:
        refs["relationship_setting"] = setting.source
    return ActivityDraftInput(refs, context)


async def _control_revision(db: AsyncSession, actor_id: str) -> str:
    control = await db.get(AgendaObservationControlRow, actor_id, populate_existing=True)
    # The public CAS revision advances for either toggle, but only a contact
    # pause/resume invalidates a drafting authorization.
    return str(control.revision - control.autonomous_epoch) if control else "0"


def modern_contact_disabled(row: ProactiveOpportunity) -> bool:
    return (
        (row.source_event_id or "").startswith(CONTACT_PLAN_REF)
        and (not get_settings().agenda_observation_enabled
             or (_life_request(row) and not get_settings().autonomous_life_enabled))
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


async def _invitation_input(
    db: AsyncSession, row: ProactiveOpportunity, window: Window, person: Subject,
    now: datetime, timezone: str, inbound_version: int, review: object,
) -> ActivityDraftInput | None:
    """Only deliberation sees the conversation. The composer gets the approved excerpt, if any."""
    from ling.kernel.work.invitation import authorized
    from ling.kernel.work.invitation_context import conversation

    settings = get_settings()
    edition = await authorized(db, settings, row, now, lock=True)
    if edition is None or row.not_before is None:
        return None
    recipient = (normalize_display_name(person.display_name) or "") if person.trust_level != "stranger" else ""
    excerpt = f"正文中的一小段原文是「{edition.excerpt}」。" if edition.excerpt else ""
    # A work is available for consideration. Only the later speaking turn
    # frames it as an announcement, without implying when it was finished.
    material: dict[str, object] = {
        "recipient": recipient, "topic_kind": "private_work_invitation", "topic": "我写完了一份作品。" + excerpt,
        "has_excerpt": bool(edition.excerpt),
    }
    zone = resolve_zone(timezone)
    decision: dict[str, object] = {
        "now": now.astimezone(zone).isoformat(), "expires_at": row.expires_at.astimezone(zone).isoformat(),
        "recipient": recipient, "topic": "我有一份写完的作品。" + excerpt,
    }
    # not_before can change due to a queue or a busy chat. Only a recorded
    # decision has an actual time she wanted to come back to this question.
    earlier = None
    if isinstance(review, dict):
        try:
            at = datetime.fromisoformat(review["at"])
            requested = datetime.fromisoformat(review["requested"])
            if at > now or requested > now:
                return None
        except (KeyError, TypeError, ValueError):
            return None
        decision["previous_review"] = {
            "当时": at.astimezone(zone).isoformat(), "想再考虑的时间": requested.astimezone(zone).isoformat(),
        }
        earlier = review.get("remark")
    context, refs, remark = await conversation(
        db, settings, window, person, edition.work.source["inspiration"]["persona"], now, zone, inbound_version,
        earlier=earlier,
    )
    decision.update(context)
    # A later choice needs a fresh occasion and the same reader. Do not store chat text.
    binding = [material, opportunity_source(row), inbound_version, refs, row.not_before.isoformat(),
               row.expires_at.isoformat(), review]
    fingerprint = hashlib.sha256(json.dumps(binding, sort_keys=True, ensure_ascii=False).encode()).hexdigest()
    return ActivityDraftInput(
        {"action": row.id, "context": fingerprint, "agenda_control": await _control_revision(db, row.actor_id),
         "invitation_remark": remark},
        material, decision_context=decision,
    )


async def _window_input(
    db: AsyncSession, row: ProactiveOpportunity, now: datetime,
) -> ActivityDraftInput | ShareDecision | None:
    from ling.domains.agenda.observation_sources import observe_agenda
    from ling.infra.agenda_source_refs import current_authored_references

    if (
        row.not_before is None or not row.not_before <= now < row.expires_at
        or row.delivery_operation_id is not None or row.delivery_state in {"uncertain", "sent", "delivered"}
        or row.acknowledged_message_id is not None
    ):
        return None
    plan_id = (row.source_event_id or "").removeprefix(CONTACT_PLAN_REF)
    independent = plan_id == "independent-release"
    plan = None if independent else await db.get(DayPlanRow, plan_id, populate_existing=True)
    if not independent and (plan is None or plan.actor_id != row.actor_id):
        return None
    target = await planned_target(db, row, now)
    if target is None:
        return None
    window, person = target
    plan_timezone = plan.timezone if plan else get_settings().user_timezone
    timezone, _ = await load_user_timezone(db, subject_id=person.id, env=plan_timezone)
    try:
        metadata: Any = json.loads(row.reason)
    except ValueError:
        return None
    life = _life_request(row)
    fields = {"motive", "cue", "topic", "facts"}
    if life:
        fields |= {"v", "need", "purpose"}
        if isinstance(metadata, dict) and metadata.get("v") == 5:
            fields.add("review")
    if (
        not isinstance(metadata, dict)
        or set(metadata) - fields
        or not isinstance(metadata.get("motive"), str)
        or not isinstance(metadata.get("cue"), str)
        or ("topic" not in metadata or metadata["topic"] is not None and not isinstance(metadata["topic"], str))
    ):
        return None
    refs = metadata.get("facts", [])
    if not isinstance(refs, list) or any(not isinstance(ref, str) for ref in refs):
        return None
    if refs and not set(refs) <= await current_authored_references(db, row.actor_id, now, refs):
        return None
    topic_ref = metadata["topic"]
    topic = None
    zone = resolve_zone(timezone)
    said_at = None
    updates: list[dict[str, str]] = []
    inbound_version = None
    purpose_revision = None
    is_original = life and metadata.get("v") == 3 and bool(original_need(topic_ref))
    is_public_result = life and metadata.get("v") == 4 and bool(public_result_need(topic_ref))
    is_invitation = life and metadata.get("v") == 5 and bool(invitation_need(topic_ref))
    clean_basis = is_original or is_public_result or is_invitation
    if independent != clean_basis:
        # Reject pre-separation candidate rows created by a mixed planner.
        return None
    if life:
        if (
            (not clean_basis and metadata.get("v") != 2) or not isinstance(metadata.get("need"), str)
            or not metadata["need"].startswith("need:") or not topic_ref
        ):
            return None
        purpose = metadata.get("purpose")
        if purpose is not None and (
            not isinstance(purpose, str)
            or (purpose_revision := await _purpose_revision(db, row.actor_id, purpose)) is None
        ):
            return None
        inbound_version, unread = await _inbound_version(db, row, now)
        if unread:
            return None
        if is_invitation:
            if invitation_need(topic_ref) != metadata["need"] or purpose is not None or refs:
                return None
            return await _invitation_input(db, row, window, person, now, timezone, inbound_version, metadata.get("review"))
        if is_public_result:
            if public_result_need(topic_ref) != metadata["need"] or purpose is not None or refs:
                return None
            released = await public_result(db, row.actor_id, now, reference=topic_ref, lock=True)
            if released is None or row.expires_at > released.expires_at:
                return None
            topic = released.text
        elif is_original:
            if (
                original_need(topic_ref) != metadata["need"] or purpose is not None or refs
            ):
                return None
            granted = await authorized_originals(
                db, actor_id=row.actor_id, window_id=window.id, subject_id=person.id,
                consent_revision=row.source_consent_revision or 0,
                target_fingerprint=row.source_target_fingerprint or "", now=now, reference=topic_ref,
                window_start=row.not_before, window_end=row.expires_at, exact_interval=True, lock=True,
            )
            topic = granted[0].approved_text if granted else None
        else:
            source = (await _scoped_topics(db, window, person, now, reference=topic_ref)).get(topic_ref)
            if source:
                topic = source.text
                said_at = source.created_at.astimezone(zone)
                # The original topic is the only independent basis for writing.
                # Later remarks inform the choice, never a second invitation.
                heard = await _scoped_topics(db, window, person, now, after=source)
                updates = [
                    {"当时": message.created_at.astimezone(zone).isoformat(), "原话": message.text}
                    for message in reversed(heard.values())
                ]
        if topic is None:
            return None
    elif topic_ref:
        topic = (await _topics(db, row.actor_id, plan_day_for(now, plan_timezone), now)).get(topic_ref)
        if topic is None:
            return None

    async def observe(audience: Audience, hint: str | None) -> Observation:
        return await observe_agenda(
            db, actor_id=row.actor_id, mode="contact", now=now, timezone=timezone,
            scope_start=row.not_before, scope_end=row.expires_at, subject_id=person.id,
            target=hint, budget=None, settings=get_settings(), audience=audience,
        )

    actor = None if clean_basis else await observe("actor", topic or metadata["cue"])
    need = contact_need_alias(actor, metadata["need"]) if actor and life else None
    if life and not clean_basis and (not actor or actor.required_omitted or not need):
        # There is still an authorized topic, but the reason to consider this
        # request can no longer be checked. It's not a decision to abandon it.
        return ShareDecision("原需求的现状暂不可核实，先不联系")
    # Do not let a private selector supply text or a retrieval hint to the recipient stage.
    recipient = None if life else await observe("recipient", topic)
    recipient_context: dict[str, object] = {
        "recipient": (normalize_display_name(person.display_name) or "") if person.trust_level != "stranger" else "",
        "topic": topic,
        "facts": recipient.model_facts() if recipient else [],
    }
    decision_context: dict[str, object] = {
        "mode": "contact", "target": "c1", "now": now.astimezone(zone).isoformat(), "timezone": timezone,
        "scope": [row.not_before.astimezone(zone).isoformat(), row.expires_at.astimezone(zone).isoformat()],
        "allowed": ["draft", "later", "pass"], "purpose": metadata["motive"],
        "facts": actor.model_facts() if actor else [],
    }
    policy = await published_memory_policy(db)
    latest = None
    if (
        not life and person.trust_level != "stranger"
        and policy.max_injected_memories > 0 and not policy.records_on_request
    ):
        latest = await _latest_contact_text(db, window, person, now, policy.max_retention_days)
        if latest and not latest.context_sources and not await has_forward_preview(db, window, latest):
            recipient_context["recent"] = latest.text
            decision_context["recent"] = latest.text
            decision_context["recent_at"] = latest.created_at.astimezone(zone).isoformat()
    setting = None
    if not clean_basis:
        from ling.kernel.relationship_setting import background

        setting = await background(
            db, actor_id=row.actor_id, window_id=window.id, subject_id=person.id, group=False,
        )
        if setting:
            recipient_context["author_background"] = decision_context["author_background"] = setting.text
        notes, _ = await choice_notes(
            db, actor_id=row.actor_id, window_id=window.id, subject_id=person.id,
            persona_id=None, group_policy=None,
        )
        if notes:
            decision_context["relationship"] = notes
    if said_at is not None:
        # Use local calendar days, including when the two messages are only
        # minutes apart across midnight. Leave the original words untouched.
        days = (now.astimezone(zone).date() - said_at.date()).days
        relative = {0: "今天", 1: "昨天"}.get(days, f"{days}天前")
        recipient_context["topic_said_at"] = said_at.isoformat()
        recipient_context["时间关系"] = f"对方是{relative}说的"
        decision_context["releasable_topic"] = {
            "id": "s1", "speaker": "对方", "said_at": said_at.isoformat(), "text": topic,
        }
    if updates:
        decision_context["这之后对方在这里说过"] = updates
    if clean_basis:
        topic_kind = "verified_public_result" if is_public_result else "new_original_expression"
        recipient_context["topic_kind"] = topic_kind
        decision_context["releasable_topic"] = {"id": "s1", "text": topic, "kind": topic_kind}
        decision_context["authorized_route"] = {
            "recipient": recipient_context["recipient"],
            "basis": "对方已允许主动联系的私聊" if is_public_result else "对方已允许主动联系的指定原私聊",
        }
    # Bind the draft to the admitted material, excluding ephemeral display time.
    binding: list[object] = [recipient_context, actor.stamp if actor else None, recipient.stamp if recipient else None]
    if setting:
        binding.append(setting.source)
    if "relationship" in decision_context:
        binding.append(decision_context["relationship"])
    if updates:
        binding.append(updates)
    if life:
        binding += [topic_ref, inbound_version, purpose_revision, row.not_before.isoformat(), row.expires_at.isoformat()]
    context_hash = hashlib.sha256(json.dumps(binding, sort_keys=True, ensure_ascii=False).encode()).hexdigest()
    required = actor.select(frozenset()).aliases if isinstance(actor, Observation) else frozenset()
    return ActivityDraftInput(
        {"action": row.id, "context": context_hash, "agenda_control": await _control_revision(db, row.actor_id),
         **({"relationship_setting": setting.source} if setting else {})},
        recipient_context, decision_context=decision_context,
        decision_required=required | {need} if need else required,
    )
