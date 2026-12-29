"""Revisit a personal intention in its original conversation, without copying the chat into a queue."""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from ling.config import get_settings
from ling.domains.agenda.timeline import resolve_zone
from ling.domains.awareness.service import AwarenessService
from ling.domains.delivery_keys import digest
from ling.domains.proactive.service import ProactivityService, ShareDecision
from ling.domains.proactive.sources import CONTACT_DEFERRED, private_followup
from ling.domains.relationship.preferences import share_pause
from ling.infra.models import ActivityRow, IntentRow, Message, ProactiveOpportunity, Subject, Window
from ling.kernel.proactive.conversation import (
    pending_input_reason,
    plain_text,
    readable,
    unquoted,
    words,
)
from ling.settings.service import published_dialogue_policy, published_memory_policy
from ling.settings.user_preferences import load_user_timezone


@dataclass(frozen=True)
class Followup:
    context: dict[str, object]
    revision: str
    latest: dict[str, str] | None


async def unavailable(db: AsyncSession, row: ProactiveOpportunity, now: datetime) -> ShareDecision | None:
    """A temporary hold is not a decision to abandon the original wish."""
    policy = await published_dialogue_policy(db)
    if not policy.proactive_delivery_enabled:
        return ShareDecision("主动投递已关闭")
    if (await share_pause(db, row.subject_id, now=now)).paused:
        return ShareDecision("用户已暂停主动分享")
    if reason := await pending_input_reason(db, row.target_window_id or "", row.subject_id, now):
        return ShareDecision(reason)
    zone, _ = await load_user_timezone(db, subject_id=row.subject_id, env=get_settings().user_timezone)
    gate = await ProactivityService(db, actor_id=row.actor_id, policy=policy).gate(
        subject_id=row.subject_id, now=now, subject_timezone=zone, channel_can_proactive=True,
    )
    return None if gate.allowed else ShareDecision("，".join(gate.reasons))


async def revisit(
    db: AsyncSession, row: ProactiveOpportunity, window: Window, persona: str | None, now: datetime,
) -> Followup | None:
    """The source, latest remark and intervening words share a single recall budget.

    The caller separately checks speech_source_available, including the
    original consent revision, activity lineage and platform ownership.
    """
    if (
        not private_followup(row) or not persona or window.recovery_owner_subject_id
        or window.actor_id != row.actor_id or window.subject_id != row.subject_id
        or window.id != row.target_window_id or window.visibility != "subject_private" or window.archived
        or row.visibility not in {"window_private", "subject_private", "public"}
    ):
        return None
    person = await db.get(Subject, row.subject_id, populate_existing=True)
    if not person or person.merged_into or person.trust_level == "stranger":
        return None
    policy = await published_memory_policy(db)
    audience = await AwarenessService(db).policy(person.id)
    if policy.max_injected_memories <= 0 or policy.records_on_request or not audience.allows_long_term_memory:
        return None
    intent = await db.scalar(select(IntentRow).where(
        IntentRow.id == (row.source_event_id or "").removeprefix("intent:"),
        IntentRow.actor_id == row.actor_id, IntentRow.subject_id == row.subject_id, IntentRow.window_id == window.id,
        IntentRow.kind == "reach_out", IntentRow.state == "handed_off", IntentRow.handoff_ref == "opportunity:" + row.id,
    ).execution_options(populate_existing=True))
    if not intent:
        return None
    zone_name, _ = await load_user_timezone(db, subject_id=person.id, env=get_settings().user_timezone)
    zone = resolve_zone(zone_name)
    context: dict[str, object] = {
        "起意时间": intent.created_at.astimezone(zone).isoformat(),
        "机会截止": row.expires_at.astimezone(zone).isoformat(),
    }
    if intent.not_before:
        context["起初想联系的时间"] = intent.not_before.astimezone(zone).isoformat()
    source_intent = intent
    reference = intent.source_ref or ""
    if intent.source_kind == "activity" and reference.startswith("activity:"):
        activity = await db.get(ActivityRow, reference.removeprefix("activity:"), populate_existing=True)
        if not activity or activity.actor_id != row.actor_id or not activity.intent_id:
            return None
        parent = await db.scalar(select(IntentRow).where(
            IntentRow.id == activity.intent_id, IntentRow.kind == "act", IntentRow.state == "handed_off",
            IntentRow.actor_id == row.actor_id, IntentRow.window_id == window.id, IntentRow.subject_id == person.id,
            IntentRow.handoff_ref == intent.source_ref, IntentRow.visibility.in_(("window_private", "subject_private")),
        ).execution_options(populate_existing=True))
        if not parent:
            return None
        # The known aim and lifecycle state suffice. A checkpoint may contain
        # working notes, other materials or unverified tool output.
        context["当时在做的事"] = {"打算": parent.goal, "当前进度": activity.state}
        source_intent = parent
    kind, _, mid = (source_intent.source_ref or "").partition(":")
    if source_intent.source_kind != "message" or kind not in ("msg", "message") or not mid:
        return None
    _, heard = readable(window, person, persona, now, policy)
    # A quoted invitation must keep using the dedicated edition checks.
    admitted = unquoted(heard)
    source = await words(db, admitted.where(Message.id == mid))
    if not source:
        return None

    def said(message: Message) -> dict[str, str]:
        return {"当时": message.created_at.astimezone(zone).isoformat(), "原话": message.text}

    budget = policy.max_injected_memories
    newer = list(await db.scalars(select(Message.id).where(
        Message.window_id == window.id, Message.role == "user", Message.sequence > source.sequence,
    ).order_by(Message.sequence.desc()).limit(max(1, budget - 1))))
    # Select the positions *before* filtering. If the newest turn was not
    # available, an older one must not be represented as the current situation.
    recent: list[Message] = []
    if newer:
        rows = await db.scalars(admitted.where(Message.id.in_(newer)).order_by(Message.sequence.desc())
                                .with_for_update(read=True).execution_options(populate_existing=True))
        recent = [msg for msg in rows if plain_text(msg)]
    # An unavailable latest turn must neither erase a readable correction
    # nor turn an earlier remark into the new subject of a follow-up.
    latest = said(recent[0]) if recent and recent[0].id == newer[0] else None
    if not recent or budget > 1:
        context["当初对方说"] = said(source)
    intervening = recent[1:] if latest else recent
    if intervening:
        context["这期间对方说"] = [said(m) for m in reversed(intervening)]
    if latest:
        context["后来对方说"] = latest
    revision = digest([intent.id, row.reason, persona, audience.revision, source.id, [m.id for m in recent], context])
    # The last gate is overwritten at dispatch. Timing helps a new decision,
    # but is neither quoted material nor a binding on an already chosen draft.
    since = row.last_gate_at
    if (row.last_gate_reasons == [CONTACT_DEFERRED] and since and row.not_before
            and since < row.not_before <= now):
        context["上回我的决定"] = {
            "我决定先等一等": f"{(row.not_before - since).total_seconds() / 60:.0f} 分钟",
            "实际已等": f"{(now - since).total_seconds() / 60:.0f} 分钟",
            **({"最新这句话是在我决定等待之前说的": recent[0].created_at <= since} if latest else {}),
        }
    return Followup({"现在": now.astimezone(zone).isoformat(), **context}, revision, latest)
