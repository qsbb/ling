"""Route a locked intent. No model/network calls inside the handoff transaction."""

from __future__ import annotations

from datetime import datetime

from sqlalchemy import case, or_, select
from sqlalchemy.ext.asyncio import AsyncSession

from ling.domains.activity.service import ActivityService
from ling.domains.consent.service import ConsentService
from ling.domains.deferred import service as deferred
from ling.domains.identity.service import IdentityService
from ling.domains.intent.self_source import source_visibility
from ling.domains.intent.service import IntentService, IntentView
from ling.domains.proactive.binding import target_fingerprint
from ling.domains.proactive.service import ProactivityService
from ling.domains.proactive.sources import REASON_INTENT_DUE, private_followup
from ling.infra.memory_privacy import active_message, open_purge_exists
from ling.infra.models import (
    ActivityRow,
    ActorIntentNote,
    ConsentRule,
    ConversationAttemptSnapshot,
    DeferredReply,
    IntentRow,
    MemorySourceForgetMarker,
    Message,
    OutboxEvent,
    ProactiveDraftBinding,
    ProactiveOpportunity,
    Turn,
    Window,
    utcnow,
)
from ling.kernel.onebot_deferred import current_onebot_target
from ling.kernel.relationship_review import choice_persona, choice_sources_current


async def record_chat_followup(
    session: AsyncSession, *, actor_id: str, decision: object,
    subject_id: str, window_id: str, source_ref: str,
) -> IntentView | None:
    """The original model call may have been waiting while its inputs changed."""
    from ling.domains.intent.service import record_followup

    # Bind the inputs of this decision, including a silent turn. A model
    # cannot provide, replace or omit these references in its followup JSON.
    sources = getattr(decision, "relationship_sources", ())
    if setting := getattr(decision, "observed_setting", None):
        sources = tuple(dict.fromkeys((setting, *sources)))
    if not await choice_sources_current(
        session, actor_id=actor_id, subject_id=subject_id, window_id=window_id, sources=sources,
    ):
        return None
    return await record_followup(
        session, actor_id=actor_id, subject_id=subject_id, window_id=window_id,
        source_ref=source_ref, followup=getattr(decision, "followup", None), sources=sources,
    )


def _personal_contact(item: IntentRow | IntentView) -> bool:
    # 用户约定的完成通知走 notice 自己的约定，活动中临时想起的联系走个人授权。
    # 自主活动选中的链接也要检查个人主动联系许可。用户手选的 share_msg 另有逐次授权。
    ref = item.source_ref or ""
    return (
        item.source_kind == "message"
        or (item.source_kind == "activity" and ref.startswith("activity:"))
        or (item.source_kind == "event" and ref.startswith("share_act:"))
    )


async def contact_grant_current(session: AsyncSession, row: ProactiveOpportunity, now: datetime) -> bool:
    grant = await ConsentService(session).get(row.subject_id, "proactive_contact")
    return (grant.granted and grant.revision == row.source_consent_revision
            and (grant.valid_until is None or grant.valid_until > now))


async def followup_topic(session: AsyncSession, row: ProactiveOpportunity) -> str | None:
    """Read a checked wish for drafting or boundary checks. A legacy wish must reread the original."""
    if row.reason or not private_followup(row):
        return row.reason
    intent = await session.get(IntentRow, (row.source_event_id or "").removeprefix("intent:"))
    if (not intent or intent.actor_id != row.actor_id or intent.subject_id != row.subject_id
            or intent.window_id != row.target_window_id or intent.handoff_ref != f"opportunity:{row.id}"
            or intent.source_kind != "message" or intent.kind != "reach_out" or intent.state != "handed_off"):
        return ""
    return intent.goal[:1000] if intent.followup_sources is not None else None


async def handoff_due(
    session: AsyncSession, *, actor_id: str, now: datetime, limit: int = 20
) -> None:
    intents = IntentService(session, actor_id=actor_id)
    for item in await intents.claim_handoffs(now=now, limit=limit):
        expired = bool(item.expires_at and item.expires_at <= now)
        unavailable = item.source_kind == "self" and not await source_visibility(
            session,
            actor=actor_id,
            ref=item.source_ref or "",
            window_id=item.window_id,
            subject_id=item.subject_id,
            kind=item.kind,
        )
        if item.followup_sources and not await choice_sources_current(
            session, actor_id=actor_id, subject_id=item.subject_id, window_id=item.window_id,
            sources=item.followup_sources,
        ):
            await intents.retire_followup_topic(item.intent_id)
            unavailable = True
        reason = "expired" if expired else "source_unavailable" if unavailable else None
        ref: str | None
        if item.kind == "act":
            ref = await ActivityService(session, actor_id=actor_id).accept_intent(
                item, now=now, reason=reason
            )
        elif item.kind == "note":
            note = ActorIntentNote(
                intent_id=item.intent_id,
                actor_id=actor_id,
                text="" if reason else item.goal,
                visibility=item.visibility,
                window_id=item.window_id,
                subject_id=item.subject_id,
                source_ref=item.source_ref or "",
                state=reason or "saved",
            )
            session.add(note)
            ref = f"note:{item.intent_id}"
        elif item.kind == "reply":
            ref = None if reason else await _reply(session, actor_id, item, now)
        else:
            key = f"intent:{item.intent_id}"
            # Include legacy collector registrations during an in-place upgrade.
            prior = await session.scalar(
                select(ProactiveOpportunity)
                .where(
                    ProactiveOpportunity.actor_id == actor_id,
                    ProactiveOpportunity.source_event_id == key,
                    ProactiveOpportunity.reason_code == REASON_INTENT_DUE,
                )
                .order_by(
                    # 0121 retains delivery attempts and rejects surplus unsent rows.
                    case(
                        (
                            or_(
                                ProactiveOpportunity.delivery_operation_id.is_not(None),
                                ProactiveOpportunity.delivery_state.is_not(None),
                                ProactiveOpportunity.sent_at.is_not(None),
                                ProactiveOpportunity.state.in_(
                                    ("dispatching", "sent", "uncertain", "continued")
                                ),
                            ),
                            0,
                        ),
                        (ProactiveOpportunity.state == "rejected", 2),
                        else_=1,
                    ),
                    ProactiveOpportunity.created_at,
                    ProactiveOpportunity.id,
                )
                .limit(1)
            )
            ref = f"opportunity:{prior.id}" if prior else None
            if prior and reason and prior.state in {"candidate", "bound_candidate"}:
                await ProactivityService(session, actor_id=actor_id).mark(
                    prior.id, state="expired" if expired else "rejected", reason=reason
                )
            if ref is None and item.subject_id:
                svc = ProactivityService(session, actor_id=actor_id)
                is_link = item.source_kind == "event" and (item.source_ref or "").startswith(("share_msg:", "share_act:"))
                link = None
                if is_link:
                    from ling.kernel.im_share import share_text

                    link = await share_text(session, actor=actor_id, item=item)
                    if not link:
                        reason = reason or "source_unavailable"
                revision = None
                fingerprint = None
                if _personal_contact(item) and item.window_id:
                    # Regranting consent must not resurrect an earlier conversation.
                    revision = await session.scalar(select(ConsentRule.revision).join(
                        IntentRow, IntentRow.subject_id == ConsentRule.subject_id,
                    ).where(
                        IntentRow.id == item.intent_id, ConsentRule.scope == "proactive_contact",
                        ConsentRule.granted.is_(True), ConsentRule.updated_at <= IntentRow.created_at,
                        or_(ConsentRule.valid_until.is_(None), ConsentRule.valid_until > now),
                    ))
                    window = await session.get(Window, item.window_id)
                    if window is not None:
                        fingerprint = target_fingerprint(window)
                    if revision is None or fingerprint is None:
                        reason = reason or "主动联系授权或原会话已失效"
                opp = await svc.propose(
                    source_consent_revision=revision, source_target_fingerprint=fingerprint,
                    subject_id=item.subject_id,
                    kind="public_link" if is_link else "reach_out",
                    # Don't duplicate a revocable inference. Read it only in
                    # memory when this particular contact is considered.
                    reason="" if item.source_kind == "message" and item.followup_sources != () else item.goal,
                    source_event_id=key,
                    dedupe_key=key,
                    reason_code=REASON_INTENT_DUE,
                    visibility=item.visibility,
                    not_before=item.not_before,
                    best_until=item.expires_at,
                    target_window_id=item.window_id, draft_text=link if not reason else None,
                )
                assert opp is not None
                if reason:
                    await svc.mark(
                        opp.opportunity_id,
                        state="expired" if expired else "rejected",
                        reason=reason,
                    )
                ref = f"opportunity:{opp.opportunity_id}"
        if ref is None:
            # An undeliverable speech intent has no valid conversation/subject to register in.
            # Leave the receiving lane's terminal receipt without inventing a target.
            event = OutboxEvent(
                id=f"decline_{item.intent_id}",
                topic=f"speech.{item.kind}.declined",
                state="done",
                processed_at=now,
                payload={
                    "intent_id": item.intent_id,
                    "reason": reason or "no_original_target",
                },
            )
            session.add(event)
            ref = f"speech_receipt:{event.id}"
        await session.flush()
        await intents.handed_off(item.intent_id, ref)


async def _reply(session: AsyncSession, actor: str, item: IntentView, now: datetime) -> str | None:
    if not item.window_id or not item.subject_id or item.source_kind != "message":
        return None
    window = await session.get(Window, item.window_id)
    ref = (item.source_ref or "").removeprefix("message:").removeprefix("msg:")
    source = await session.get(Message, ref)
    if (
        not window
        or window.actor_id != actor
        or window.archived
        or window.subject_id != item.subject_id
        or not source
        or source.window_id != window.id
        or source.role != "user"
        or not source.turn_id
        or source.sender_subject_id not in {None, item.subject_id}
        or source.state != "completed"
        or source.retracted_at
        or source.recalled_at
        or source.memory_hidden_at
    ):
        return None
    target = None
    if window.channel not in deferred.SUPPORTED_CHANNELS:
        target = await current_onebot_target(
            session, window_id=window.id, subject_id=item.subject_id
        )
        if target is None:
            return None
    row = await deferred.schedule(
        session,
        actor_id=actor,
        window_id=window.id,
        subject_id=item.subject_id,
        source_turn_id=source.turn_id,
        source_message_id=source.id,
        input_sequence=source.sequence,
        applied_delay_ms=0,
        requested_delay_ms=0,
        clamped=False,
        now=now,
        delivery_target=target,
    )
    if row is None:
        row = await session.get(
            DeferredReply, deferred.defer_reply_id_for(source.turn_id), with_for_update=True
        )
        if (
            not row
            or row.actor_id != actor
            or row.window_id != window.id
            or row.source_message_id != source.id
            or row.intent_id not in {None, item.intent_id}
        ):
            return None
    row.intent_id = item.intent_id
    return f"deferred_reply:{row.id}"


async def speech_source_available(
    session: AsyncSession, row: ProactiveOpportunity, *, now: datetime | None = None,
    hold_for_receipt: bool = False, retire_invalid: bool = True,
) -> bool:
    event_id = row.source_event_id or ""
    if row.reason_code != REASON_INTENT_DUE or not event_id.startswith("intent:"):
        return True
    lock = {"read": True} if hold_for_receipt else None
    intent = await session.get(
        IntentRow, event_id.removeprefix("intent:"), populate_existing=True, with_for_update=lock,
    )
    if not intent or intent.actor_id != row.actor_id:
        return False
    # Existing opportunities created before exact expiry binding can still
    # have a longer lifetime than the original wish.
    if private_followup(row) and (
        intent.kind != "reach_out" or (intent.expires_at and intent.expires_at <= (now or utcnow()))
    ):
        return False
    if _personal_contact(intent):
        if (not row.target_window_id or intent.window_id != row.target_window_id
                or intent.subject_id != row.subject_id or intent.state != "handed_off"
                or intent.handoff_ref != f"opportunity:{row.id}"):
            return False
        if hold_for_receipt:
            # Even when recall is off, the original permission and source
            # must remain current through the Web receipt. Lock only IDs.
            await session.scalar(select(ConsentRule.id).where(
                ConsentRule.subject_id == row.subject_id, ConsentRule.scope == "proactive_contact",
            ).with_for_update(read=True))
        if not await contact_grant_current(session, row, now or utcnow()):
            return False
        target = await session.scalar(select(Window).where(
            Window.id == row.target_window_id, Window.actor_id == row.actor_id,
            Window.subject_id == row.subject_id, Window.visibility == "subject_private",
            Window.archived.is_(False), ~open_purge_exists(row.subject_id),
        ).execution_options(populate_existing=True))
        if target is None or target_fingerprint(target) != row.source_target_fingerprint:
            return False
        if target.channel != "web" and not await IdentityService(session).owns_private_window(target, row.subject_id):
            return False
        if intent.source_kind == "message" and intent.kind == "reach_out":
            if intent.followup_sources is None and row.reason:
                # A pending legacy topic has no proof of its relationship inputs.
                return False
            if intent.followup_sources and (not intent.goal or not await choice_sources_current(
                session, actor_id=row.actor_id, subject_id=row.subject_id, window_id=target.id,
                sources=intent.followup_sources, hold_for_receipt=hold_for_receipt,
            )):
                if retire_invalid and not hold_for_receipt:
                    await IntentService(session, actor_id=row.actor_id).retire_followup_topic(intent.id)
                return False
        if intent.source_kind == "activity":
            from ling.domains.activity_sources import source_current

            activity = await session.get(
                ActivityRow, (intent.source_ref or "").removeprefix("activity:"),
                populate_existing=True, with_for_update=lock,
            )
            if (not activity or activity.actor_id != row.actor_id or not activity.intent_id
                    or not await source_current(session, activity)):
                return False
            intent = await session.get(IntentRow, activity.intent_id, populate_existing=True, with_for_update=lock)
            if not intent or intent.window_id != target.id or intent.subject_id != row.subject_id:
                return False
        if intent.source_kind == "message":
            prefix, _, mid = (intent.source_ref or "").partition(":")
            if prefix not in {"msg", "message"} or not mid:
                return False
            if (intent.kind == "reach_out" and row.draft_text and not intent.followup_sources
                    and await session.get(ProactiveDraftBinding, row.id) is None):
                # A directly supplied draft lacks a generation binding. Reuse
                # the original turn's effective persona, never an unverified
                # legacy goal or a new role selected during the pause.
                if intent.followup_sources is None:
                    return False
                attempt = await session.scalar(select(ConversationAttemptSnapshot).join(
                    Turn, Turn.id == ConversationAttemptSnapshot.turn_id,
                ).join(Message, Message.turn_id == Turn.id).where(
                    Message.id == mid, Turn.window_id == target.id, ConversationAttemptSnapshot.attempt == Turn.attempt,
                ))
                persona = attempt.persona_id if attempt else target.persona_id
                if not await choice_sources_current(
                    session, actor_id=row.actor_id, subject_id=row.subject_id, window_id=target.id,
                    sources=(choice_persona(persona or ""),), hold_for_receipt=hold_for_receipt,
                ):
                    return False
            source = select(Message.id).where(
                Message.id == mid, Message.window_id == target.id, Message.role == "user",
                Message.sender_subject_id == row.subject_id, Message.recovery_record_only.is_(False),
                ~select(MemorySourceForgetMarker.message_id).where(MemorySourceForgetMarker.message_id == mid).exists(),
                active_message(),
            )
            return bool(await session.scalar(source.with_for_update(read=True) if hold_for_receipt else source))
    if row.kind == "public_link":
        from ling.kernel.im_share import share_text

        link = await share_text(session, actor=row.actor_id, item=intent)
        return bool(link and link == row.draft_text and intent.window_id == row.target_window_id
                    and intent.subject_id == row.subject_id and row.output_modality == "text")
    source_ref = intent.source_ref or ""
    if intent.source_kind == "activity" and source_ref.startswith("notice:"):
        from ling.domains.activity_promises import available
        from ling.infra.models import ActivityCompletionNotice

        notice = await session.get(ActivityCompletionNotice, source_ref.removeprefix("notice:"))
        return await available(session, notice=notice, actor=row.actor_id,
                               window_id=row.target_window_id, subject_id=row.subject_id)
    return intent.source_kind != "self" or bool(
        await source_visibility(
            session,
            actor=row.actor_id,
            ref=intent.source_ref or "",
            window_id=row.target_window_id,
            subject_id=row.subject_id,
            kind="reach_out",
        )
    )
