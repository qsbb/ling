"""Generate proactive drafts only after selecting and binding a target window."""

from __future__ import annotations

import asyncio
import logging
from collections.abc import Awaitable, Callable
from datetime import timedelta
from typing import TYPE_CHECKING

from sqlalchemy import and_, or_, select, true

from ling.contracts.model_output import parse_model_json
from ling.contracts.v1 import Modality
from ling.domains.proactive.binding import (
    CLAIM_STALE_SECONDS,
    begin_generation,
    claim_draft,
    draft_time_allowed,
    finish_generation,
    release_preparing,
    target_fingerprint,
)
from ling.domains.proactive.draft import (
    ActivityDraftInput,
    choose_contact,
    decide_window_contact,
    draft_for,
    draft_window_recipient,
    trim_to_sentence,
)
from ling.domains.proactive.service import ShareDecision
from ling.domains.proactive.sources import (
    REASON_COMMITMENT_DUE,
    REASON_SCHEDULE_CONTACT,
    RECONSIDER_AT_DUE,
)
from ling.infra.db import session_scope
from ling.infra.models import ProactiveDraftBinding, ProactiveOpportunity, Window, utcnow
from ling.settings.window_policy import FixedConfigReader, runtime_window_snapshot

if TYPE_CHECKING:
    from ling.domains.proactive.draft import ContactChoice
    from ling.ports.channel import ChannelConnector
    from ling.settings.service import ConfigService
    from ling.settings.window_policy import RuntimeWindowSnapshot

logger = logging.getLogger(__name__)
_CONTACT_RECONSIDER_DELAY = timedelta(minutes=10)


async def _target(
    *, actor_id: str, subject_id: str, pinned: str | None = None,
    connector_for_window: Callable[[Window], Awaitable[ChannelConnector | None]],
) -> tuple[Window, bool] | None:
    async with session_scope() as session:
        windows = list((await session.scalars(
            select(Window).where(
                Window.actor_id == actor_id,
                Window.subject_id == subject_id,
                Window.visibility == "subject_private",
                Window.archived.is_(False),
                Window.channel.in_(("onebot", "qqbot", "web")),
            ).where(Window.id == pinned if pinned is not None else true()).order_by(Window.last_message_at.desc().nulls_last(), Window.id)
        )).all())
    for window in windows:
        if window.channel == "web":
            continue
        if not window.platform_reference:
            continue
        connector = await connector_for_window(window)
        if connector is None:
            continue
        capabilities = connector.capabilities()
        if capabilities.enabled and capabilities.supports_private and capabilities.supports_proactive:
            return window, bool(capabilities.media_supported(Modality.audio))
    web = next((window for window in windows if window.channel == "web"), None)
    return (web, True) if web is not None else None


async def draft_bound_pending(
    *,
    actor_id: str,
    router: object,
    config: ConfigService,
    connector_for_window: Callable[[Window], Awaitable[ChannelConnector | None]],
    voice_help_for: Callable[[Window, RuntimeWindowSnapshot, bool], Awaitable[tuple[str, bool]]],
    interpret_draft: Callable[[str], tuple[str, str, bool]],
    limit: int = 5,
    intent_source_ok=None,
    activity_input=None,
    only_reason: str | None = None,
    only_opportunity_id: str | None = None,
) -> dict[str, int]:
    """Use short claims; never hold a database transaction during model generation."""
    now = utcnow()
    async with session_scope() as session:
        ids = list((await session.scalars(
            select(ProactiveOpportunity.id)
            .outerjoin(ProactiveDraftBinding, ProactiveDraftBinding.opportunity_id == ProactiveOpportunity.id)
            .where(
                ProactiveOpportunity.actor_id == actor_id,
                *([ProactiveOpportunity.reason_code == only_reason] if only_reason else []),
                *([ProactiveOpportunity.id == only_opportunity_id] if only_opportunity_id else []),
                ProactiveOpportunity.state.in_(("candidate", "drafting")),
                ProactiveOpportunity.draft_text.is_(None),
                draft_time_allowed(now),
                ProactiveOpportunity.expires_at > now,
                or_(
                    ProactiveDraftBinding.opportunity_id.is_(None),
                    and_(
                        ProactiveDraftBinding.state.in_(("preparing", "generating")),
                        ProactiveDraftBinding.updated_at <= now - timedelta(seconds=CLAIM_STALE_SECONDS),
                    ),
                ),
            )
            .order_by(ProactiveOpportunity.created_at, ProactiveOpportunity.id)
            .limit(limit)
        )).all())
    drafted = failed = 0
    for opportunity_id in ids:
        async with session_scope() as session:
            claim = await claim_draft(session, opportunity_id=opportunity_id, actor_id=actor_id)
        if claim is None:
            continue
        started = False
        try:
            async with session_scope() as session:
                row = await session.get(ProactiveOpportunity, opportunity_id)
                pinned = row.target_window_id if row else None
            target = await _target(actor_id=actor_id, subject_id=claim.subject_id, pinned=pinned,
                                   connector_for_window=connector_for_window)
            if target is None:
                async with session_scope() as session:
                    await release_preparing(session, claim=claim)
                continue
            window, audio_supported = target
            selected_target = target_fingerprint(window)
            snapshot = await runtime_window_snapshot(config, window.id)
            speech = snapshot.config.for_window(window)
            voice_hint, voice_allowed = await voice_help_for(window, snapshot, audio_supported)
            activity: ActivityDraftInput | None = None
            async with session_scope() as session:
                row = await session.get(ProactiveOpportunity, opportunity_id)
                if row and row.reason_code in RECONSIDER_AT_DUE:
                    if not activity_input:
                        await release_preparing(session, claim=claim)
                        continue
                    decision = await activity_input(session, row, now=utcnow(), policy=snapshot.config.dialogue)
                    if isinstance(decision, ShareDecision):
                        await release_preparing(session, claim=claim)
                        if row.state == "candidate":
                            row.last_gate_at, row.last_gate_allowed = utcnow(), False
                            row.last_gate_reasons = [decision.reason]
                            if decision.terminal:
                                row.state, row.rejected_reason = "rejected", decision.reason
                            else:
                                row.not_before = utcnow() + timedelta(minutes=1)
                        continue
                    activity = decision
                elif row and intent_source_ok is not None and not await intent_source_ok(session, row):
                    await release_preparing(session, claim=claim)
                    if row.state == "candidate":
                        row.state = "rejected"
                        row.rejected_reason = "原来想提起这件事的来源现在不可用"
                    continue
                started = await begin_generation(
                    session, claim=claim, snapshot=snapshot, actor_id=actor_id,
                    target_window_id=window.id, expected_target=selected_target,
                    activity_context=activity.references if activity else None,
                )
                opportunity = await session.get(ProactiveOpportunity, opportunity_id)
            if not started or opportunity is None:
                async with session_scope() as session:
                    await release_preparing(session, claim=claim)
                continue

            async def hint(
                _opportunity: ProactiveOpportunity, _effective: object, text: str = voice_hint,
            ) -> str:
                return text

            persona = snapshot.persona.view
            if activity is not None and activity.decision_context is not None:
                decision_persona = ""
                if persona:
                    decision_persona = (
                        persona.public_profile_voice() if activity.context.get("topic_kind") in {
                            "new_original_expression", "verified_public_result",
                        }
                        else persona.decision_context("private", purpose="proactive")
                    )
                decision = await decide_window_contact(
                    opportunity=opportunity, router=router, config=speech, activity=activity,
                    persona=decision_persona,
                )
                content = None
                decline_reason = None
                reconsider_at = decision.review_at if decision else None
                if decision is not None and decision.decision == "pass":
                    decline_reason = "角色选择这次不联系"
                elif decision is not None and decision.decision == "draft":
                    # Re-read the scoped materials and gate after the private decision. An
                    # altered/revoked snapshot never unlocks a draft with stale content.
                    async with session_scope() as session:
                        current = await session.get(ProactiveOpportunity, opportunity_id)
                        fresh = await activity_input(
                            session, current, now=utcnow(), policy=snapshot.config.dialogue,
                        ) if current is not None else None
                    if isinstance(fresh, ShareDecision):
                        if fresh.terminal:
                            decline_reason = fresh.reason
                        else:
                            reconsider_at = utcnow() + timedelta(minutes=1)
                    elif fresh is not None and fresh.references == activity.references:
                        wording = await draft_window_recipient(
                            opportunity=opportunity, router=router, config=speech, activity=fresh,
                            voice=persona.public_profile_voice() if persona else "",
                        )
                        if wording is not None:
                            if wording[0]:
                                content = wording[1]
                            else:
                                decline_reason = "角色选择这次不联系"
                    else:
                        reconsider_at = utcnow() + timedelta(minutes=1)
                async with session_scope() as session:
                    if content:
                        current = await session.get(ProactiveOpportunity, opportunity_id)
                        checked = await activity_input(
                            session, current, now=utcnow(), policy=snapshot.config.dialogue,
                        ) if current is not None else None
                        if isinstance(checked, ShareDecision):
                            content = None
                            if checked.terminal:
                                decline_reason = checked.reason
                            else:
                                reconsider_at = utcnow() + timedelta(minutes=1)
                        elif checked is None or checked.references != activity.references:
                            content = None
                            reconsider_at = utcnow() + timedelta(minutes=1)
                    result = await finish_generation(
                        session, claim=claim, text=content, reconsider_at=reconsider_at,
                        decline_reason=decline_reason,
                    )
                drafted += result == "ready"
                failed += result not in {"ready", "deferred"} and decline_reason is None
                continue
            # 生活分享本身已有留给自己、稍后再想等选项，只作一次决定。
            contact: ContactChoice | None = "draft"
            # 已约定的提醒按约执行。普通机会始终能等或放弃，与人设编辑方式无关。
            if activity is None and opportunity.reason_code != REASON_COMMITMENT_DUE:
                contact = await choose_contact(
                    opportunity=opportunity, router=router, config=snapshot.config,
                    persona=persona.decision_context("private", purpose="proactive") if persona else "",
                )
            text = None
            if contact == "draft":
                text = await draft_for(
                    None, opportunity=opportunity, router=router,
                    config_reader=FixedConfigReader(speech),
                    persona=persona.decision_context(
                        "private", purpose="proactive", decision=activity is not None,
                    ) if persona is not None else "",
                    voice_help_for=hint, activity=activity,
                )
            reconsider_at = utcnow() + _CONTACT_RECONSIDER_DELAY if contact == "wait" else None
            chose_privacy = contact == "skip"
            decline_reason = "角色选择这次不联系" if chose_privacy else None
            if activity and text:
                try:
                    result_data = parse_model_json(text)
                except (ValueError, RecursionError):
                    result_data = None
                choice = result_data if isinstance(result_data, dict) else {}
                action = choice.get("action")
                if opportunity.reason_code == REASON_SCHEDULE_CONTACT:
                    allowed = {"share": {"action", "text"}, "keep": {"action"}, "later": {"action", "after_minutes"}}
                    if not isinstance(action, str) or set(choice) != allowed.get(action):
                        action = None
                text = None
                if action == "share" and isinstance(choice.get("text"), str) and choice["text"].strip():
                    text = trim_to_sentence(choice["text"].strip())
                elif action == "keep":
                    chose_privacy = True
                    decline_reason = "决定留给自己"
                elif action == "chat":
                    reconsider_at = opportunity.expires_at
                elif action == "later" and type(choice.get("after_minutes")) is int and choice["after_minutes"] > 0:
                    delay = choice["after_minutes"]
                    remaining = (opportunity.expires_at - now).total_seconds() / 60
                    reconsider_at = opportunity.expires_at if delay >= remaining else now + timedelta(minutes=delay)
                else:
                    decline_reason = "未取得有效分享决定"
            content, modality, rejected = interpret_draft(text) if text is not None else (None, "text", False)
            rejected = rejected or (modality == "voice" and not voice_allowed)
            async with session_scope() as session:
                result = await finish_generation(
                    session, claim=claim, text=content, modality=modality, rejected=rejected,
                    reconsider_at=reconsider_at, decline_reason=decline_reason,
                )
            drafted += result == "ready"
            failed += result not in {"ready", "deferred"} and not chose_privacy
        except asyncio.CancelledError:
            async with session_scope() as session:
                if started:
                    await finish_generation(session, claim=claim, text=None)
                else:
                    await release_preparing(session, claim=claim)
            raise
        except Exception as exc:  # noqa: BLE001 - one draft must not block other candidates
            logger.warning("主动草稿暂不可用 opportunity=%s type=%s", opportunity_id, type(exc).__name__)
            async with session_scope() as session:
                if started:
                    await finish_generation(session, claim=claim, text=None)
                else:
                    await release_preparing(session, claim=claim)
            failed += 1
    return {"drafted": drafted, "failed": failed, "considered": len(ids)}
