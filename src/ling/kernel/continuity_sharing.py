"""Connect simulated activity, conversation evidence, and proactive delivery."""

from __future__ import annotations

import re
from collections.abc import AsyncIterator, Awaitable, Callable
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta, tzinfo
from typing import TYPE_CHECKING
from zoneinfo import ZoneInfo

from sqlalchemy import Select, String, case, cast, func, literal, or_, select, update
from sqlalchemy.ext.asyncio import AsyncSession

from ling.config import get_settings
from ling.contracts.v1 import TurnState
from ling.domains.activity_phrasing import simulation_text
from ling.domains.agenda.contacts import CONTACT_PLAN_REF
from ling.domains.consent.service import ConsentService
from ling.domains.delivery_keys import digest
from ling.domains.evidence import EvidenceKind, activity_evidence_kind
from ling.domains.identity.service import IdentityService
from ling.domains.memory.experience import PLACE_REFERENCE, active_message
from ling.domains.memory.purge import has_open_purge
from ling.domains.proactive.binding import target_fingerprint
from ling.domains.proactive.draft import ActivityDraftInput
from ling.domains.proactive.service import ProactivityService, ShareDecision
from ling.domains.proactive.sources import (
    CONTACT_TOPIC_BLOCKED,
    REASON_ACTIVITY_DONE,
    REASON_COMMITMENT_DUE,
    REASON_SCHEDULE_CONTACT,
    Candidate,
    private_followup,
)
from ling.domains.relationship.continuity import reply_boundaries
from ling.domains.relationship.preferences import blocks_topic, preferences, share_pause
from ling.infra.models import (
    ActivityRow,
    ConsentRule,
    DeliveryReceiptRow,
    MemoryEpisode,
    MemoryRow,
    Message,
    Operation,
    ProactiveDraftBinding,
    ProactiveOpportunity,
    RelationshipState,
    SpeakLeaseRow,
    Subject,
    Turn,
    Window,
    WorldPlace,
    utcnow,
)
from ling.kernel.activity_creative import can_recount
from ling.kernel.activity_focus import current_view
from ling.kernel.audience import AudienceSnapshot
from ling.kernel.autonomy import make_situation_reader
from ling.kernel.intent_handoff import (
    contact_grant_current,
    followup_topic,
    speech_source_available,
)
from ling.kernel.proactive.conversation import pending_input_reason, readable, unquoted, words
from ling.kernel.scheduled_contact import (
    modern_contact_disabled,
    modern_contact_window_busy,
    original_expression_recipient,
    scheduled_contact_has_unread,
    scheduled_input,
)
from ling.ports.config import DialoguePolicy
from ling.settings.service import published_life_policy, published_memory_policy
from ling.settings.user_preferences import load_user_timezone

if TYPE_CHECKING:
    from ling.kernel.turn import Initiative
    from ling.kernel.turn_settlement import StagedReply

SHARE_LIFETIME = timedelta(hours=16)
DRAFT_FRESHNESS = timedelta(minutes=8)


@dataclass(frozen=True)
class ShareEvidence:
    activity: ActivityRow
    place: WorldPlace
    window: Window
    subject_id: str
    memory_id: str
    conversation: str
    boundary_text: str
    experience: str | None = None
    place_reference: str | None = None


def _recollection(retention: int):
    """Project only an eligible event, without joining an assertion or its raw message."""
    from ling.infra.gist_privacy import available_batch, not_folded
    from ling.infra.models import MemoryGist as Gist
    from ling.infra.models import MemoryGistBatch as Batch

    return select(
        Gist.id, Gist.gist, Gist.title, Gist.mentioned_at.label("at"),
        Batch.subject_id, Batch.window_id,
        ("gist:" + Batch.id + ":" + cast(Batch.version, String)).label("experience"),
    ).join(Batch, Batch.id == Gist.batch_id).where(
        available_batch(retention_days=retention), not_folded(None, retention),
        Batch.visibility == "subject_private", Gist.muted.is_(False),
        # Tentative impressions alone do not supply an event to share.
        Gist.evidence["relationship"].astext.is_distinct_from("impression"),
    )


def _place_sources(now: datetime, retention: int, experiences: bool):
    from sqlalchemy.orm import aliased

    if experiences:
        event = _recollection(retention).subquery().c
        return select(
            event.id, event.subject_id, event.window_id, event.at, event.gist.label("text"),
            (event.title + " " + event.gist).label("boundary_text"),
            event.experience, (event.title + " " + event.gist).label("cue"),
            literal(None, type_=String).label("prior"), literal(None, type_=String).label("prior_id"),
        ).subquery()

    previous = aliased(Message)
    return select(
        MemoryRow.id, MemoryRow.subject_id, MemoryRow.source_window_id.label("window_id"),
        MemoryRow.valid_from.label("at"), MemoryRow.text, Message.text.label("boundary_text"),
        literal(None, type_=String).label("experience"),
        MemoryRow.value.label("cue"), previous.id.label("prior_id"),
        case((
            MemoryRow.value.op("~")(PLACE_REFERENCE.pattern)
            & (previous.window_id == Message.window_id) & (previous.sender_subject_id == MemoryRow.subject_id)
            & (previous.role == "user") & previous.retracted_at.is_(None)
            & previous.memory_hidden_at.is_(None) & previous.recalled_at.is_(None)
            & (previous.state == "completed") & (previous.sequence < Message.sequence)
            & (previous.created_at >= now - timedelta(days=retention))
            & (previous.created_at >= now - func.make_interval(0, 0, 0, MemoryRow.retention_days)),
            previous.text,
        )).label("prior"),
    ).join(Message, Message.id == MemoryRow.source_message_id).outerjoin(
        MemoryEpisode,
        (MemoryEpisode.source_message_id == Message.id)
        & (MemoryEpisode.window_id == Message.window_id)
        & (MemoryEpisode.subject_id == MemoryRow.subject_id)
        & (MemoryEpisode.visibility == MemoryRow.visibility)
        & (MemoryEpisode.source_visibility == MemoryRow.source_visibility)
        & MemoryEpisode.archived_at.is_(None),
    ).outerjoin(previous, previous.id == MemoryEpisode.previous_message_id).where(
        MemoryRow.slot == "likes", MemoryRow.kind == "assertion",
        MemoryRow.visibility == "subject_private", MemoryRow.source_visibility == "subject_private",
        MemoryRow.retracted.is_(False), MemoryRow.archived_at.is_(None),
        or_(MemoryRow.valid_until.is_(None), MemoryRow.valid_until > now),
        Message.created_at >= now - timedelta(days=retention),
        Message.created_at >= now - func.make_interval(0, 0, 0, MemoryRow.retention_days),
        Message.window_id == MemoryRow.source_window_id, Message.role == "user",
        Message.sender_subject_id == MemoryRow.subject_id, active_message(),
    ).subquery()


async def _source(
    session: AsyncSession, *, actor_id: str, now: datetime, retention: int, experiences: bool,
    activity_id: str | None = None, memory_id: str | None = None, subject_id: str | None = None,
    window_id: str | None = None,
) -> list[ShareEvidence]:
    # The source itself supplies the private target. Session order or a similar
    # display name must never pick a different recipient. An observed
    # activity's place, not a verb in its title, connects it to a memory.
    places = _place_sources(now, retention, experiences)
    memory = places.c
    location = func.lower(WorldPlace.name)
    direct = func.strpos(func.lower(memory.cue), location) > 0
    query = (
        select(
            ActivityRow, WorldPlace, Window, memory.subject_id, memory.id,
            memory.text, memory.boundary_text, memory.experience, case((~direct, memory.prior_id)),
        )
        .select_from(ActivityRow)
        .join(WorldPlace, WorldPlace.id == ActivityRow.place_id)
        .join(places, or_(direct, func.strpos(func.lower(memory.prior), location) > 0))
        .join(Window, Window.id == memory.window_id)
        .where(
            ActivityRow.actor_id == actor_id, WorldPlace.actor_id == actor_id,
            ActivityRow.origin == "simulated", ActivityRow.state == "completed",
            ActivityRow.completion_evidence.startswith("kind=simulated_outcome;"),
            ActivityRow.simulation_observed_at.is_not(None),
            ActivityRow.ended_at <= now, memory.at <= ActivityRow.ended_at,
            ActivityRow.visibility.in_(("subject_private", "public")),
            Window.actor_id == actor_id, Window.subject_id == memory.subject_id,
            Window.visibility == "subject_private", Window.archived.is_(False),
            Window.channel.in_(("web", "onebot", "qqbot")), func.length(WorldPlace.name) >= 2,
            select(ConsentRule.id).where(
                ConsentRule.subject_id == Window.subject_id, ConsentRule.scope == "proactive_contact",
                ConsentRule.granted.is_(True), or_(ConsentRule.valid_until.is_(None), ConsentRule.valid_until > now),
            ).correlate(Window).exists(),
        )
    )
    if activity_id is None:
        query = query.where(ActivityRow.ended_at > now - SHARE_LIFETIME)
    else:
        query = query.where(ActivityRow.id == activity_id)
    if memory_id is not None:
        query = query.where(memory.id == memory_id)
    if subject_id is not None:
        query = query.where(memory.subject_id == subject_id)
    if window_id is not None:
        query = query.where(Window.id == window_id)
    # A single place can match many memories. Read in batches and retain
    # the newest source per window, so an inaccessible window can be skipped
    # without losing another eligible source for the same outing.
    rows = await session.stream(query.order_by(
        ActivityRow.ended_at.desc(), memory.at.desc(), memory.id, ActivityRow.id,
    ).execution_options(yield_per=80))
    evidence = []
    eligible: dict[str, bool] = {}
    seen: set[tuple[str, str, str]] = set()
    try:
        async for row in rows:
            item = ShareEvidence(*row)
            activity = item.activity
            key = activity.id, item.subject_id, item.window.id
            if key in seen:
                continue
            seen.add(key)
            if activity.id not in eligible:
                eligible[activity.id] = (activity_evidence_kind(activity) is EvidenceKind.simulated_outcome
                                         and await can_recount(session, activity))
            if eligible[activity.id]:
                evidence.append(item)
    finally:
        await rows.close()
    return evidence


async def _owns_target(session: AsyncSession, *, window: Window, subject_id: str) -> bool:
    if window.channel == "web":
        return window.subject_id == subject_id
    return await IdentityService(session).owns_private_window(window, subject_id)


async def activity_candidates(session: AsyncSession, *, actor_id: str, now: datetime) -> list[Candidate]:
    policy = await published_memory_policy(session)
    if policy.max_injected_memories <= 0 or policy.gist_mode == "records":
        return []
    candidates: list[Candidate] = []
    seen: set[tuple[str, str]] = set()
    for item in await _source(
        session, actor_id=actor_id, now=now, retention=policy.max_retention_days,
        experiences=policy.gist_mode == "active",
    ):
        activity, window = item.activity, item.window
        key = (activity.id, item.subject_id)
        if key in seen or activity.ended_at is None:
            continue
        if not await _owns_target(session, window=window, subject_id=item.subject_id):
            continue
        grant = await ConsentService(session).get(item.subject_id, "proactive_contact")
        if not grant.granted or (grant.valid_until is not None and grant.valid_until <= now):
            continue
        audience = await AudienceSnapshot.freeze(
            session, subject_id=item.subject_id, window_id=window.id, window_visibility=window.visibility,
        )
        if not audience.allows_long_term_memory() or await has_open_purge(session, subject_id=item.subject_id):
            continue
        seen.add(key)
        candidates.append(Candidate(
            subject_id=item.subject_id, reason_code=REASON_ACTIVITY_DONE, source_event_id=f"activity:{activity.id}",
            reason="活动地点与此前的对话有关", not_before=activity.ended_at,
            best_until=activity.ended_at + SHARE_LIFETIME, related_memory_id=item.memory_id,
            target_window_id=window.id,
            source_consent_revision=grant.revision, source_target_fingerprint=target_fingerprint(window),
        ))
    return candidates


async def share_evidence(
    session: AsyncSession, row: ProactiveOpportunity, *, now: datetime,
) -> ShareEvidence | None:
    activity_id = (row.source_event_id or "").removeprefix("activity:")
    if not (activity_id and row.related_memory_id and row.target_window_id):
        return None
    if await has_open_purge(session, subject_id=row.subject_id):
        return None
    if not await contact_grant_current(session, row, now):
        return None
    policy = await published_memory_policy(session)
    if policy.max_injected_memories <= 0 or policy.gist_mode == "records":
        return None
    items = await _source(
        session, actor_id=row.actor_id, now=now, retention=policy.max_retention_days,
        activity_id=activity_id, memory_id=row.related_memory_id, subject_id=row.subject_id,
        window_id=row.target_window_id, experiences=policy.gist_mode == "active",
    )
    if not items:
        return None
    item = items[0]
    audience = await AudienceSnapshot.freeze(
        session, subject_id=row.subject_id, window_id=item.window.id, window_visibility=item.window.visibility,
    )
    if (
        row.source_target_fingerprint != target_fingerprint(item.window) or not audience.allows_long_term_memory()
        or not await _owns_target(
        session, window=item.window, subject_id=row.subject_id,
        )
    ):
        return None
    return item


async def _share_status(session: AsyncSession, row: ProactiveOpportunity, window: Window) -> str | None:
    web_saved = row.state == "sent" and window.channel == "web" and row.rejected_reason == "web"
    if not web_saved and await _receipt(session, row, window=window) is None:
        return None
    if row.acknowledged_message_id and await session.scalar(select(Message.id).where(
        Message.id == row.acknowledged_message_id, Message.window_id == window.id,
        Message.sender_subject_id == row.subject_id, Message.role == "user", active_message(),
    )):
        return {
            "received": "对方说已收到",
            "understood": "对方表示理解，是否认可仍未知",
            "misunderstood": "对方描述了与分享理由不同的理解",
            "agreed": "对方明确认可了本次分享",
        }.get(row.acknowledgement or "", "对方是否阅读、理解或认可仍未知")
    return "对方是否阅读、理解或认可仍未知"


async def _share_context_now(
    session: AsyncSession, row: ProactiveOpportunity, item: ShareEvidence, *, persona: str | None, now: datetime,
    local: tzinfo = UTC,
) -> ActivityDraftInput:
    latest = None
    if persona and not item.experience:
        policy = await published_memory_policy(session)
        person = await session.get(Subject, row.subject_id, populate_existing=True)
        if (person and not person.merged_into and person.trust_level != "stranger"
                and not policy.records_on_request and policy.max_injected_memories > 1):
            # A hidden/retracted latest message leaves no recent topic. Never
            # substitute an earlier conversation or read an attachment preview.
            position = await session.scalar(select(Message.id).where(
                Message.window_id == item.window.id, Message.role == "user",
            ).order_by(Message.sequence.desc()).limit(1))
            _, heard = readable(item.window, person, persona, now, policy)
            latest = await words(session, unquoted(heard).where(Message.id == position))

    # Silence carries no read receipt or refusal. Only the choice gets
    # timing and acknowledgement, never the other draft or its topic.
    previous = None
    previous_ref = None
    last = await session.scalar(select(ProactiveOpportunity).where(
        ProactiveOpportunity.actor_id == row.actor_id, ProactiveOpportunity.subject_id == row.subject_id,
        ProactiveOpportunity.target_window_id == item.window.id, ProactiveOpportunity.id != row.id,
        ProactiveOpportunity.reason_code == REASON_ACTIVITY_DONE,
        ProactiveOpportunity.state == "sent", ProactiveOpportunity.sent_at <= now,
    ).order_by(ProactiveOpportunity.sent_at.desc(), ProactiveOpportunity.id).limit(1))
    if (last and last.sent_at and (status := await _share_status(session, last, item.window))
            and await share_evidence(session, last, now=now)):
        # Keep the evidence independent of the recipient's display timezone.
        previous_ref = digest({"发出时间": last.sent_at.isoformat(), "回应": status})
        previous = {"发出时间": last.sent_at.astimezone(local).isoformat(), "回应": status}

    current = await current_view(session, actor=row.actor_id, window=item.window)
    refs = {"message_id": latest.id if latest else None, "activity_id": current.activity_id if current else None}
    if previous_ref:
        refs["previous_share"] = previous_ref
    if latest:
        refs["remark"] = digest([latest.id, latest.created_at.isoformat(), latest.text])
    if item.experience:
        refs["experience"] = item.experience
    conversation = item.conversation
    if item.place_reference:
        refs["place_reference"] = item.place_reference
        conversation = f"前文提到了{item.place.name}。后文的地点指代未确认。{conversation}"
    from ling.kernel.relationship_setting import background

    setting = await background(
        session, actor_id=row.actor_id, window_id=item.window.id, subject_id=row.subject_id, group=False,
    )
    if setting:
        refs["relationship_setting"] = setting.source
    return ActivityDraftInput(
        refs,
        {
            **({"作者设定": setting.text} if setting else {}),
            **({"上次在这里分享活动": previous} if previous else {}),
            "模拟活动": simulation_text(item.activity, ended=True) if item.activity.schedule_segment_id else item.activity.kind,
            "地点": item.place.name,
            "结束时间": item.activity.ended_at.astimezone(local).isoformat() if item.activity.ended_at else None,
            "当时聊过": conversation,
            "最近的话题": latest.text if latest else None,
            **({"最近交谈时间": latest.created_at.astimezone(local).isoformat()} if latest else {}),
            "当前活动": current.attention.render() if current else None,
        },
    )


@dataclass(frozen=True)
class ContactContinuation:
    """Server-side selection from one exact private turn's trusted action menu."""

    action_id: str
    turn_id: str
    window_id: str
    subject_id: str
    express: Callable[[Initiative], Awaitable[StagedReply | None]] | None = None


async def continuation_current(
    session: AsyncSession, row: ProactiveOpportunity, *, now: datetime, turn: ContactContinuation,
) -> bool:
    """Only the current holder and current inbound can waive the active-chat barrier."""
    if (
        row.id != turn.action_id or row.target_window_id != turn.window_id or row.subject_id != turn.subject_id
        or row.reason_code != REASON_SCHEDULE_CONTACT or not (row.source_event_id or "").startswith(CONTACT_PLAN_REF)
        or row.not_before is None or not row.not_before <= now < row.expires_at
    ):
        return False
    lease = await session.scalar(select(SpeakLeaseRow.actor_id).join(
        Window, SpeakLeaseRow.window_id == Window.id,
    ).join(Turn, SpeakLeaseRow.turn_id == Turn.id).where(
        SpeakLeaseRow.actor_id == row.actor_id, SpeakLeaseRow.window_id == turn.window_id,
        SpeakLeaseRow.turn_id == turn.turn_id, SpeakLeaseRow.expires_at > now,
        Window.actor_id == row.actor_id, Window.subject_id == turn.subject_id,
        Window.visibility == "subject_private", Window.archived.is_(False),
        Turn.window_id == turn.window_id, Turn.state == TurnState.streaming.value,
    ))
    if lease is None:
        return False
    inbound = (await session.execute(select(Message.turn_id, Message.sender_subject_id).where(
        Message.window_id == turn.window_id, Message.role == "user", active_message(),
    ).order_by(Message.sequence.desc()).limit(1))).first()
    return inbound == (turn.turn_id, turn.subject_id)


async def available_contact_continuation(
    session: AsyncSession, *, actor_id: str, turn_id: str, window_id: str, subject_id: str, now: datetime,
) -> str | None:
    """Offer one existing due action; no motive or private material enters dialogue."""
    from ling.domains.agenda.observation_sources import agenda_contact_paused

    if await agenda_contact_paused(session, actor_id):
        return None
    row = await session.scalar(select(ProactiveOpportunity).where(
        ProactiveOpportunity.actor_id == actor_id, ProactiveOpportunity.subject_id == subject_id,
        ProactiveOpportunity.target_window_id == window_id,
        ProactiveOpportunity.reason_code == REASON_SCHEDULE_CONTACT,
        ProactiveOpportunity.source_event_id.startswith(CONTACT_PLAN_REF),
        ProactiveOpportunity.state.in_(("candidate", "bound_candidate")),
        ProactiveOpportunity.delivery_operation_id.is_(None), ProactiveOpportunity.delivery_state.is_(None),
        ProactiveOpportunity.not_before <= now, ProactiveOpportunity.expires_at > now,
    ).order_by(ProactiveOpportunity.not_before, ProactiveOpportunity.id).limit(1))
    if row is None or modern_contact_disabled(row):
        return None
    turn = ContactContinuation(row.id, turn_id, window_id, subject_id)
    if not await continuation_current(session, row, now=now, turn=turn):
        return None
    return row.id if await share_decision(session, row, now=now, continuation=turn) is None else None


async def activity_draft_context(
    session: AsyncSession, row: ProactiveOpportunity, *, now: datetime, policy: DialoguePolicy, timezone: str | None,
    continuation: ContactContinuation | None = None, persona: str | None = None, holding_floor: bool = False,
) -> ActivityDraftInput | ShareDecision:
    if not row.target_window_id:
        return ShareDecision("原会话目标已不可用", True)
    zone, _ = await load_user_timezone(session, subject_id=row.subject_id, env=timezone)
    if row.reason_code == REASON_SCHEDULE_CONTACT:
        from ling.domains.agenda.observation_sources import agenda_contact_paused

        if modern_contact_disabled(row):
            return ShareDecision("新版日程联系暂未启用")
        if await agenda_contact_paused(session, row.actor_id):
            return ShareDecision("可选日程联系已暂停")
        if await modern_contact_window_busy(session, row, now):
            return ShareDecision("当前有已确认安排，稍后复核")
        if await scheduled_contact_has_unread(session, row, now):
            return ShareDecision("原私聊有未读来信，暂缓联系")
        inputs = await scheduled_input(session, row, now)
        if isinstance(inputs, ShareDecision):
            return inputs
        if inputs is None:
            if await scheduled_contact_has_unread(session, row, now):
                return ShareDecision("原私聊有未读来信，暂缓联系")
            return ShareDecision("私聊计划或授权已失效", True)
        block = await share_decision(session, row, now=now, scheduled=inputs, continuation=continuation)
    else:
        item = await share_evidence(session, row, now=now)
        if item is None:
            return ShareDecision("共同经历或授权已不可用", True)
        block = await share_decision(session, row, now=now, evidence=item, holding_floor=holding_floor)
        if block:
            return block
        inputs = await _share_context_now(session, row, item, now=now, persona=persona, local=ZoneInfo(zone))
    if block:
        return block
    if not policy.proactive_delivery_enabled:
        return ShareDecision("主动投递已关闭")
    gate = await ProactivityService(session, actor_id=row.actor_id, policy=policy).gate(
        subject_id=row.subject_id, now=now, subject_timezone=zone, channel_can_proactive=True,
    )
    if not gate.allowed:
        return ShareDecision("；".join(gate.reasons))
    if row.reason_code == REASON_SCHEDULE_CONTACT or holding_floor:
        # Modern scheduled contacts separate choice and wording; stored legacy windows
        # have no separate choice call. Once a turn holds the speaking lease
        # only recheck the references, without reading a new situation.
        return inputs
    # 每次想起这件事都重新看一眼自己的状态。感受只供这次选择，不作为发送许可或草稿失效条件。
    situation = await make_situation_reader(
        session, actor_id=row.actor_id, window_id=row.target_window_id, subject_id=row.subject_id,
        life_policy=await published_life_policy(session),
    )()
    inputs.context.update({
        "当前时间": now.astimezone(ZoneInfo(zone)).isoformat(),
        "当前精力": situation.energy_label,
        "当前心情": situation.affect_text or None,
        "对这段对话的感受": situation.load_text or None,
        "彼此的关系": situation.relationship_hint or None,
    })
    return inputs


async def share_decision(
    session: AsyncSession, row: ProactiveOpportunity, *, now: datetime, holding_floor: bool = False,
    evidence: ShareEvidence | None = None,
    scheduled: ActivityDraftInput | None = None,
    continuation: ContactContinuation | None = None,
) -> ShareDecision | None:
    from ling.domains.result_notices import work_contact

    if row.reason_code == "action_test":
        if not row.target_window_id:
            return ShareDecision("原会话目标已不可用", True)
        recipient = await original_expression_recipient(
            session, actor=row.actor_id, subject_id=row.subject_id, window_id=row.target_window_id, now=now,
        )
        binding = await session.get(ProactiveDraftBinding, row.id)
        # Ignore only this attempt's own output. A new inbound with no turn id
        # must still interrupt the next part.
        own_id = (binding.snapshot or {}).get("message_id") if binding else None
        latest = (await session.execute(select(Message.sequence, Message.role).where(
            Message.window_id == row.target_window_id,
            or_(Message.role != "actor", Message.id.is_distinct_from(own_id)
                & or_(Message.turn_id.is_distinct_from(f"proactive_{row.id}"),
                      Message.output_modality.is_distinct_from("voice"))),
        ).order_by(Message.sequence.desc()).limit(1))).one_or_none()
        if not recipient or recipient.revision != row.source_consent_revision:
            return ShareDecision("主动联系授权失效或分享已暂停，请核对权限", True)
        if recipient.fingerprint != row.source_target_fingerprint or not binding:
            return ShareDecision("原会话的账号或绑定已经变化，请重新选择会话", True)
        watermark = (binding.snapshot or {}).get("last_sequence")
        if watermark != (latest.sequence if latest else None):
            if latest and latest.role == "user" and latest.sequence > (watermark or 0):
                return ShareDecision("对方已有新来信，停止发送剩余内容", True)
            return ShareDecision("会话内容已经变化，请查看最新消息", True)
    if blocked := await work_contact(session, row):
        return ShareDecision(blocked, True)
    if not await speech_source_available(session, row, now=now):
        return ShareDecision("原来想提起这件事的来源现在不可用", True)
    if row.reason_code == REASON_COMMITMENT_DUE or row.kind in {"commitment_due", "user_asked_later"}:
        return None
    if continuation is not None and not await continuation_current(session, row, now=now, turn=continuation):
        return ShareDecision("这次私聊已不再持有该联系动作")
    if (await share_pause(session, row.subject_id, now=now)).paused:
        return ShareDecision("用户已暂停主动分享")
    checks_input = (
        row.reason_code == REASON_ACTIVITY_DONE or private_followup(row)
        or (row.reason_code == REASON_SCHEDULE_CONTACT and continuation is None)
    )
    if checks_input and (reason := await pending_input_reason(session, row.target_window_id or "", row.subject_id, now)):
        return ShareDecision(reason)
    rules = await preferences(
        session, actor_id=row.actor_id, subject_id=row.subject_id, scope="private", active_only=True,
    )
    boundaries = [rule.text for rule in rules if rule.kind == "boundary"]
    if legacy := await session.scalar(select(RelationshipState.boundaries).where(
        RelationshipState.actor_id == row.actor_id, RelationshipState.subject_id == row.subject_id,
    )):
        boundaries += [label for label in legacy if isinstance(label, str)]
    # A participant restricts a subject of conversation. Storage keys,
    # identifiers and unrelated pieces joined at a field boundary are not topics.
    topics: list[object] = [row.draft_text]
    expected = None
    if row.reason_code == REASON_SCHEDULE_CONTACT:
        from ling.domains.agenda.observation_sources import agenda_contact_paused

        if modern_contact_disabled(row):
            return ShareDecision("新版日程联系暂未启用")
        if await agenda_contact_paused(session, row.actor_id):
            return ShareDecision("可选日程联系已暂停")
        if await modern_contact_window_busy(session, row, now):
            return ShareDecision("当前有已确认安排，稍后复核")
        if await scheduled_contact_has_unread(session, row, now):
            return ShareDecision("原私聊有未读来信，暂缓联系")
        current = scheduled or await scheduled_input(session, row, now)
        if isinstance(current, ShareDecision):
            return current
        if current is None:
            if await scheduled_contact_has_unread(session, row, now):
                return ShareDecision("原私聊有未读来信，暂缓联系")
            return ShareDecision("私聊计划或授权已失效", True)
        expected = current.references
        if current.decision_context is None:
            topics.extend((row.reason, current.context.get("当时想聊"), current.context.get("当时想谈的事情")))
        else:
            topics.append(current.context.get("topic"))
            if not current.context.get("topic_kind"):
                topics.append(current.decision_context.get("purpose"))
    elif row.reason_code == REASON_ACTIVITY_DONE:
        item = evidence or await share_evidence(session, row, now=now)
        if item is None:
            if not await contact_grant_current(session, row, now):
                return ShareDecision("主动联系授权已失效", True)
            return ShareDecision("共同经历已不可用", True)
        topics.extend((item.place.name, item.boundary_text))
        if row.draft_text and not holding_floor:
            binding = await session.get(ProactiveDraftBinding, row.id, populate_existing=True)
            persona = (binding.snapshot or {}).get("persona_id") if binding else None
            expected = (await _share_context_now(session, row, item, now=now, persona=persona)).references
    elif boundaries:
        topics.append(await followup_topic(session, row))
    if boundaries and any(blocks_topic(text, boundaries) for text in topics if isinstance(text, str)):
        return ShareDecision(CONTACT_TOPIC_BLOCKED, True)
    if holding_floor or row.reason_code not in {REASON_SCHEDULE_CONTACT, REASON_ACTIVITY_DONE}:
        return None
    if row.draft_text:
        binding = await session.get(ProactiveDraftBinding, row.id, populate_existing=True)
        if (binding is None or binding.state != "ready" or binding.target_window_id != row.target_window_id
                or (binding.snapshot or {}).get("activity_context") != expected
                or binding.updated_at + DRAFT_FRESHNESS <= now):
            return ShareDecision("分享时机或话题已变化，重新考虑")
    # A finished conversation is context. Only an active speaker or
    # unprocessed input holds the floor, except for its own continuation.
    busy = await session.scalar(select(SpeakLeaseRow.window_id).join(Window, Window.id == SpeakLeaseRow.window_id).where(
        SpeakLeaseRow.actor_id == row.actor_id, Window.subject_id == row.subject_id, SpeakLeaseRow.expires_at > now,
    ).limit(1))
    if busy and continuation is None:
        return ShareDecision("用户正在对话，稍后复核")
    return None


def _share_receipts(window: Window, subject_id: str) -> Select[tuple[DeliveryReceiptRow]]:
    return select(DeliveryReceiptRow).join(
        Operation, Operation.id == DeliveryReceiptRow.operation_id,
    ).where(
        Operation.kind == "delivery",
        Operation.actor_id == window.actor_id, Operation.subject_id == subject_id,
        Operation.payload["source"].as_string() == "proactive",
        Operation.payload["target_window_id"].as_string() == window.id,
        DeliveryReceiptRow.channel == window.channel, DeliveryReceiptRow.state.in_(("sent", "delivered")),
    )


async def _receipt(
    session: AsyncSession, row: ProactiveOpportunity, *, window: Window, platform_id: str | None = None,
) -> DeliveryReceiptRow | None:
    if row.state != "sent" or not row.delivery_operation_id:
        return None
    query = _share_receipts(window, row.subject_id).where(
        Operation.payload["opportunity_id"].as_string() == row.id,
        or_(Operation.id == row.delivery_operation_id,
            Operation.payload["contact_turn"].as_string().is_not(None) & (Operation.state == "succeeded")),
    )
    if platform_id is not None:
        query = query.where(DeliveryReceiptRow.platform_message_id == platform_id)
    return await session.scalar(query.order_by(DeliveryReceiptRow.observed_at.desc()).limit(1))


async def _matching_shares(
    session: AsyncSession, *, window: Window, subject_id: str, text: str, now: datetime,
    quoted_platform_id: str | None = None,
) -> AsyncIterator[tuple[ProactiveOpportunity, ShareEvidence]]:
    if window.visibility != "subject_private" or window.subject_id != subject_id or window.archived:
        return
    query = select(ProactiveOpportunity).where(
        ProactiveOpportunity.actor_id == window.actor_id, ProactiveOpportunity.subject_id == subject_id,
        ProactiveOpportunity.target_window_id == window.id,
        ProactiveOpportunity.reason_code == REASON_ACTIVITY_DONE,
    )
    if quoted_platform_id is not None:
        # A quote identifies a particular delivery, regardless of intervening
        # outings. Recheck the source and the exact operation before crediting it.
        receipts = _share_receipts(window, subject_id).where(
            DeliveryReceiptRow.platform_message_id == quoted_platform_id,
        ).with_only_columns(Operation.payload["opportunity_id"].as_string())
        query = query.where(ProactiveOpportunity.state == "sent", ProactiveOpportunity.id.in_(receipts))
    else:
        # Resolve the named place first. Unrelated activities consume neither
        # the matching window nor a memory lookup.
        query = query.join(
            ActivityRow, ProactiveOpportunity.source_event_id == literal("activity:") + ActivityRow.id,
        ).join(WorldPlace, WorldPlace.id == ActivityRow.place_id).where(
            ActivityRow.actor_id == window.actor_id, WorldPlace.actor_id == window.actor_id,
            func.strpos(text, WorldPlace.name) > 0,
            ProactiveOpportunity.created_at >= now - timedelta(days=14),
        )
    rows = await session.scalars(query.order_by(ProactiveOpportunity.created_at.desc(), ProactiveOpportunity.id))
    for row in rows:
        item = await share_evidence(session, row, now=now)
        if item is not None and (quoted_platform_id is not None or item.place.name in text):
            yield row, item


async def _conversation_share(
    session: AsyncSession, *, window: Window, subject_id: str, text: str, now: datetime,
) -> tuple[ProactiveOpportunity, ShareEvidence, str] | None:
    # The participant brought up the place. Use the ordinary reply scope,
    # without granting permission for a proactive message or reading its draft.
    boundaries = None
    async for row, item in _matching_shares(session, window=window, subject_id=subject_id, text=text, now=now):
        if boundaries is None:
            boundaries = await reply_boundaries(session, window=window, subject_id=subject_id)
        place = item.place.name
        if blocks_topic(place, boundaries):
            continue
        if status := await _share_status(session, row, window):
            return row, item, f"关于{place}的分享已确认发出。{status}。"
        if row.state in {"failed", "uncertain"}:
            status = "未送达" if row.state == "failed" else "投递结果未知"
            return row, item, f"关于{place}的分享{status}。"
        blocked_opening = row.state == "rejected" and row.rejected_reason == CONTACT_TOPIC_BLOCKED
        if row.state not in {"candidate", "drafting", "bound_candidate"} and not blocked_opening:
            continue
        if row.expires_at <= now or not item.activity.ended_at:
            continue
        if item.activity.schedule_segment_id:
            context = f"{simulation_text(item.activity, ended=True)}关联地点是{place}。"
        elif item.activity.kind == "walking":
            context = f"在模拟活动中经过{place}。"
        else:
            context = f"模拟活动「{item.activity.kind}」已结束。关联地点是{place}。"
        if blocks_topic(context, boundaries):
            continue
        zone, _ = await load_user_timezone(session, subject_id=subject_id, env=get_settings().user_timezone)
        ended = item.activity.ended_at.astimezone(ZoneInfo(zone))
        return row, item, f"{context}结束时间 {ended.isoformat()}。"
    return None


async def share_context(
    session: AsyncSession, *, window: Window, subject_id: str, text: str,
    dependencies: list[str] | None = None,
) -> str:
    match = await _conversation_share(session, window=window, subject_id=subject_id, text=text, now=utcnow())
    if not match:
        return ""
    _, item, context = match
    if item.experience and dependencies is not None:
        dependencies.append(item.experience)
    return context


def _share_feedback(raw: str, place: str) -> str | None:
    """只记本人对这次分享的直接表态，话题前缀可省略。"""
    if re.search(r'[？?「“"]|(?:如果|假如|要是)|(?:没(?:有)?|不)(?:收|看|认同|同意|明白|懂)', raw):
        return None
    statement = re.sub(rf"^(?:关于)?{re.escape(place)}[，,：:\s]*", "", raw)
    if re.match(r"我(?:之前|刚才)?(?:理解错了|误会了|以为)", statement):
        return "misunderstood"
    if re.match(r"我(?:认同|同意)(?:了)?(?=$|[，,。！!\s]|你(?:的|说))", statement):
        return "agreed"
    if re.match(r"我明白你的意思|我懂你为什么", statement):
        return "understood"
    if re.match(r"我(?:已经|刚才|刚)?(?:(?:收|看)到(?:了|你发)|看过了)", statement):
        return "received"
    return None


async def acknowledge_share(
    session: AsyncSession, *, window: Window, subject_id: str, source: Message, quoted_platform_id: str | None,
) -> None:
    raw = source.text.strip()
    if "我" not in raw:
        return
    now = utcnow()
    confirmed: tuple[str, str] | None = None
    async for row, item in _matching_shares(
        session, window=window, subject_id=subject_id, text=raw, now=now, quoted_platform_id=quoted_platform_id,
    ):
        if row.state != "sent" or not row.sent_at or source.created_at < row.sent_at:
            continue
        receipt = await _receipt(session, row, window=window, platform_id=quoted_platform_id)
        if quoted_platform_id is not None:
            if receipt is None or receipt.platform_message_id != quoted_platform_id:
                continue
        elif receipt is None and not (window.channel == "web" and row.rejected_reason == "web"):
            continue
        if confirmed:
            return  # A response to two possible shares cannot identify either.
        confirmed = row.id, item.place.name
    if confirmed:
        share_id, place = confirmed
        level = _share_feedback(raw, place)
        if level is None:
            return
        await session.execute(update(ProactiveOpportunity).where(
            ProactiveOpportunity.id == share_id, ProactiveOpportunity.state == "sent",
        ).values(acknowledged_message_id=source.id, acknowledgement=level))


async def note_natural_continuation(
    session: AsyncSession, *, window: Window, subject_id: str, turn_id: str, reply: str,
) -> None:
    if window.visibility != "subject_private" or not re.search(r"想起|刚才|刚在|刚走|刚路过", reply):
        return
    latest = await session.scalar(select(Message.text).where(
        Message.window_id == window.id, Message.turn_id == turn_id, Message.role == "user", active_message(),
    ).order_by(Message.sequence.desc()).limit(1))
    if not latest:
        return
    now = utcnow()
    match = await _conversation_share(session, window=window, subject_id=subject_id, text=latest, now=now)
    if not match:
        return
    row, item, _ = match
    if item.place.name in reply:
        await session.execute(update(ProactiveOpportunity).where(
            ProactiveOpportunity.id == row.id,
            ProactiveOpportunity.state.in_(("candidate", "drafting", "bound_candidate")),
        ).values(state="continued", draft_text=None, rejected_reason="已在对话中分享"))
