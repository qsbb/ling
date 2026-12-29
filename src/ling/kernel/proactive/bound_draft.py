"""Generate proactive drafts only after selecting and binding a target window."""

from __future__ import annotations

import asyncio
import json
import logging
from collections.abc import Awaitable, Callable
from dataclasses import replace
from datetime import datetime, timedelta
from typing import TYPE_CHECKING

from sqlalchemy import and_, func, or_, select, true

from ling.capabilities.channel_status import delivery_blocker
from ling.contracts.v1 import Modality
from ling.domains.proactive.binding import (
    CLAIM_STALE_SECONDS,
    begin_followup_turn,
    begin_generation,
    claim_draft,
    draft_time_allowed,
    finish_generation,
    release_preparing,
    target_fingerprint,
)
from ling.domains.proactive.contact_time import elapsed_minutes
from ling.domains.proactive.draft import (
    ActivityDraftInput,
    WindowDecision,
    choose_contact,
    decide_activity_contact,
    decide_window_contact,
    draft_for,
)
from ling.domains.proactive.service import ShareDecision
from ling.domains.proactive.sources import (
    CONTACT_DECLINED,
    REASON_ACTIVITY_DONE,
    REASON_COMMITMENT_DUE,
    REASON_INTENT_DUE,
    RECONSIDER_AT_DUE,
    optional_contact,
    private_followup,
)
from ling.infra.db import session_scope
from ling.infra.models import Message, ProactiveDraftBinding, ProactiveOpportunity, Window, utcnow
from ling.kernel.attention_state import current_attention
from ling.kernel.intent_handoff import followup_topic
from ling.kernel.proactive.followup import revisit, unavailable
from ling.models.router import RequestWithdrawn
from ling.settings.window_policy import FixedConfigReader, runtime_window_snapshot

if TYPE_CHECKING:
    from ling.ports.channel import ChannelConnector
    from ling.settings.service import ConfigService
    from ling.settings.window_policy import RuntimeWindowSnapshot

logger = logging.getLogger(__name__)
_CONTACT_RECONSIDER_DELAY = timedelta(minutes=10)
_TEMPORARY_HOLD = timedelta(minutes=1)
_INVALID_EXPRESSION = "草稿表达控制无效"


async def _target(
    *, actor_id: str, subject_id: str, pinned: str | None, dialogue: bool,
    connector_for_window: Callable[[Window], Awaitable[ChannelConnector | None]],
) -> tuple[Window, ChannelConnector | None] | ShareDecision:
    async with session_scope() as session:
        windows = list((await session.scalars(
            select(Window).where(
                Window.actor_id == actor_id,
                Window.subject_id == subject_id,
                Window.visibility == "subject_private",
                Window.archived.is_(False),
                Window.id == pinned if pinned is not None else true(),
            ).order_by(Window.last_message_at.desc().nulls_last(), Window.id)
        )).all())
    reasons: list[str] = []
    for window in sorted(windows, key=lambda w: w.channel == "web"):
        if window.contact_unavailable:
            reasons.append("原私聊已不可联系")
            continue
        if window.channel == "web":
            return window, None
        if window.channel not in {"onebot", "qqbot"}:
            reasons.append("当前渠道尚未接入主动联系")
            continue
        if not window.platform_reference:
            reasons.append("原私聊缺少平台会话标识")
            continue
        if dialogue and window.trusted_instance_key is None:
            reasons.append("无法确认原私聊所属的连接实例，请先从原账号接收一条新消息")
            continue
        connector = await connector_for_window(window)
        if connector is None:
            reasons.append("原私聊绑定的连接未就绪，请检查连接状态")
            continue
        if reason := delivery_blocker(connector, proactive=True):
            reasons.append(reason)
            continue
        if window.platform_account_ref and getattr(connector, "configured_account_id", None) != window.platform_account_ref:
            reasons.append("当前登录账号与原私聊绑定的账号不匹配")
            continue
        return window, connector
    return ShareDecision(reasons[0] if reasons else "没有可用的私聊窗口")


async def _last_sequence(session, window_id: str) -> int | None:
    return await session.scalar(select(Message.sequence).where(
        Message.window_id == window_id,
    ).order_by(Message.sequence.desc()).limit(1))


async def _decide(
    opportunity, router, config, persona, activity, now, recheck, attention, reader=None, followup=None,
) -> WindowDecision | None:
    if activity is None:
        choice = await choose_contact(
            opportunity=opportunity, router=router, config=config,
            persona=persona.decision_context("private", purpose="proactive") if persona else "",
            reader=reader.context if reader else None, recheck=recheck,
            conversation=followup.context if followup else None,
            attention=attention,
        )
        if isinstance(choice, datetime):
            return WindowDecision("later", choice)
        if choice == "recent":
            return WindowDecision("recent")
        if choice == "wait":
            return WindowDecision("later", now + _CONTACT_RECONSIDER_DELAY)
        if choice == "skip":
            return WindowDecision("pass")
        return WindowDecision("draft") if choice == "draft" else None
    profile = persona.decision_context("private", purpose="proactive") if persona else ""
    if activity.decision_context is not None:
        activity = replace(activity, decision_context={**activity.decision_context, **attention})
        # An invitation is scoped to this persona's own verified owner.
        # Its private decision may use character traits, not expression-only examples.
        if persona and activity.context.get("topic_kind") in {"new_original_expression", "verified_public_result"}:
            profile = persona.public_profile_voice(decision=True)
        return await decide_window_contact(
            opportunity=opportunity, router=router, config=config, activity=activity, persona=profile,
            recheck_authorization=recheck,
        )
    return await decide_activity_contact(
        opportunity=opportunity, router=router, config=config, persona=profile, now=now,
        activity=replace(activity, context={**activity.context, **attention}),
        recheck_authorization=recheck,
    )


def _initiative(
    opportunity, activity: ActivityDraftInput | None, *, replying_to_reader: bool = False,
    recent: dict[str, str] | None = None, minutes_since_remark: int | None = None,
) -> tuple[str, str, bool]:
    """Only recipient material crosses the boundary from deliberation to dialogue."""
    wish = "此刻想主动和对方聊聊"
    if activity is None:
        if recent:
            return (
                "这一次只想接住对方后来提到的这件事。你想放下之前的话题，专心听对方说。"
                "不借旧话题打比方，不虚构对方的经历、你们的共同回忆或自己做过的事",
                json.dumps({"对方后来在这里说": recent}, ensure_ascii=False), False,
            )
        # A handoff from this conversation carries its original, rechecked topic.
        # Never send mixed planning notes or the private decision transcript.
        topic = opportunity.reason if (
            opportunity.reason_code == REASON_INTENT_DUE and opportunity.target_window_id
            and (opportunity.source_event_id or "").startswith("intent:")
            and opportunity.visibility in {"window_private", "subject_private", "public"}
        ) else ""
        if replying_to_reader and topic:
            wish = (
                "想接着上次的事找对方说话。你是作者，作品当时已经定稿，眼前的人曾回复你的作品邀请。"
                "这次没有附上原稿或阅读进度，不能虚构作品原句、情节或读者的感受。"
                "直接向这位读者表达自己的来意"
            )
        elif topic and minutes_since_remark is not None:
            wish = (
                "时间已经过去。你现在正主动给对方发这条消息。表达这次的来意，别把它重新约到以后。"
                "不要编造你们聊过的话、任何人的经历或近况"
            )
            details = {"想谈的事": topic, "从那句话算起已过": f"{minutes_since_remark} 分钟"}
            return wish, json.dumps(details, ensure_ascii=False), False
        elif topic and private_followup(opportunity):
            wish = (
                "想邀请对方聊聊这件事。现在只想把这句来意说出口。"
                "不要虚构对方的经历、作品内容或自己做过的事"
            )
        return wish, json.dumps({"想谈的事": topic}, ensure_ascii=False) if topic else "", False
    material = activity.context
    if material.get("topic_kind") == "new_original_expression":
        wish = "第一次提起自己的想法。这件事没有和对方讨论过"
    elif material.get("topic_kind") == "verified_public_result":
        wish = "第一次和对方分享自己已核实的公开成果。没有证据表明对方参与过或已经看过"
    elif material.get("topic_kind") == "private_work_invitation":
        material = dict(material)
        wish = "想问问眼前这个人，愿不愿意读我写好的作品。只说邀请对方的那句话，读稿入口由界面提供。"
        if material.pop("has_excerpt", False):
            wish += "如果有摘录，可以引用这句正文。"
        wish += "保留不知道的细节，不添加标题、情节、创作经过、对方近况或操作说明"
    elif "topic_said_at" in material and activity.decision_context:
        wish = "我现在想主动找对方聊聊这件事。原话由对方说给自己听，里面的时间和称呼都从对方当时的角度理解"
        material = {
            "对方": material["recipient"],
            "对方在这段私聊里对我说过": {"当时": material["topic_said_at"], "原话": material["topic"]},
            "现在": activity.decision_context["now"], "时间关系": material["时间关系"],
            **({"author_background": material["author_background"]} if "author_background" in material else {}),
        }
    elif "模拟活动" in material:
        wish = "我想和对方聊聊自己的这次经历"
        story: dict[str, object] = {"以前聊过": material["当时聊过"]}
        if remark := material.get("最近的话题"):
            story["对方在这段私聊里说过"] = {"当时": material.get("最近交谈时间"), "原话": remark}
        if current := material.get("当前活动"):
            story["我现在的活动"] = current
        story["我的模拟经历"] = {key: material[key] for key in ("模拟活动", "地点", "结束时间")}
        if uncertainty := material.get("我还不确定的事"):
            story["我还不确定的事"] = uncertainty
        material = story
    scoped = activity.decision_context is not None or bool(
        activity.references.get("segment") or activity.references.get("experience")
    )
    return wish, json.dumps(material, ensure_ascii=False), scoped


async def _generate(
    *, claim, snapshot, window, connector, opportunity, watermark, activity, activity_input, intent_source_ok, express,
    voice_help_for, router, now, config, attention,
) -> str:
    opportunity_id = claim.opportunity_id
    selected_target = target_fingerprint(window)
    invitation = activity is not None and activity.context.get("topic_kind") == "private_work_invitation"
    sharing = opportunity.reason_code == REASON_ACTIVITY_DONE
    personal = private_followup(opportunity)
    reader = None
    followup = None
    if activity is None and opportunity.reason_code == REASON_INTENT_DUE and window.channel == "web":
        from ling.kernel.work.invitation_context import reader_followup

        async with session_scope() as db:
            reader = await reader_followup(db, opportunity, window, snapshot.resolved.persona_id.value, now)
    if personal and not reader:
        async with session_scope() as db:
            followup = await revisit(db, opportunity, window, snapshot.resolved.persona_id.value, now)

    legacy_words = None
    if personal and not opportunity.reason:
        # Keep a private inference out of the opportunity, binding and diagnostics.
        # This detached copy goes only to the guarded model calls below.
        async with session_scope() as db:
            topic = await followup_topic(db, opportunity) if intent_source_ok is not None else ""
            if topic:
                opportunity.reason = topic
            elif topic is None:
                if reader:
                    legacy_words = reader.context.get("当初对方回复邀请")
                elif followup:
                    legacy_words = followup.context.get("当初对方说")
                if legacy_words:
                    opportunity.reason = "之前想等有空再聊，具体打算没有保留。只根据对方说过的话考虑"
            if not opportunity.reason:
                await finish_generation(session=db, claim=claim, text=None, decline_reason="无法从原消息确认想谈的事")
                return "cancelled"

    async def blocked(*, check_activity: bool) -> ShareDecision | None:
        async with session_scope() as db:
            bound = await db.get(ProactiveDraftBinding, opportunity_id)
            row = await db.get(ProactiveOpportunity, opportunity_id)
            route = await db.get(Window, window.id)
            if (not bound or bound.claim_token != claim.token or bound.state != "generating"
                    or not row or row.state != "drafting"):
                return ShareDecision("本次联系已取消或由其他任务接手", True)
            if row.expires_at <= utcnow():
                return ShareDecision("本次联系已过期", True)
            if not route or route.archived or route.contact_unavailable or target_fingerprint(route) != selected_target:
                return ShareDecision("原私聊窗口已失效", True)
            if route.platform_account_ref != window.platform_account_ref:
                return ShareDecision("原私聊绑定的账号已变化", True)
            if personal and (hold := await unavailable(db, row, utcnow())):
                return hold
            if await current_attention(db, row.actor_id, utcnow()) != attention:
                return ShareDecision("手头活动已变化，稍后重新考虑")
            current_snapshot = snapshot
            if personal or activity is not None:
                current_snapshot = await runtime_window_snapshot(config, window.id)
                if (current_snapshot.resolved.persona_id.value != snapshot.resolved.persona_id.value
                        or current_snapshot.persona_revision != snapshot.persona_revision):
                    return ShareDecision("原会话人设已变化，稍后重新考虑")
            if activity is not None:
                if check_activity or sharing:
                    fresh = await activity_input(
                        db, row, now=utcnow(), policy=current_snapshot.config.dialogue,
                        persona=snapshot.resolved.persona_id.value, holding_floor=not check_activity,
                    )
                else:
                    # Revalidate the authorized sources without treating
                    # the speaking lease held by our own turn as busy.
                    from ling.kernel.scheduled_contact import scheduled_input

                    fresh = await scheduled_input(db, row, utcnow())
                if isinstance(fresh, ShareDecision):
                    return fresh
                if fresh is None or fresh.references != activity.references:
                    return ShareDecision("联系资料已变化，稍后重新考虑")
            if intent_source_ok is not None and not await intent_source_ok(db, row):
                return ShareDecision("原来想提起这件事的来源现在不可用", True)
            if await _last_sequence(db, window.id) != watermark:
                return ShareDecision("原会话已变化，稍后重新考虑")
            if reader:
                fresh_reader = await reader_followup(db, row, route, snapshot.resolved.persona_id.value, utcnow())
                if not fresh_reader or fresh_reader.revision != reader.revision:
                    return ShareDecision("读者回复或取阅许可已变化，稍后重新考虑")
            elif personal:
                fresh_followup = await revisit(db, row, route, snapshot.resolved.persona_id.value, utcnow())
                if (fresh_followup.revision if fresh_followup else None) != (followup.revision if followup else None):
                    return ShareDecision("私聊近况或活动进度已变化，稍后重新考虑")
        return None

    async def current() -> bool:
        # The coordinator now holds the speaker lease. It cannot use the
        # outside-of-chat busy check until this turn releases its lease.
        return await blocked(check_activity=False) is None

    async def recheck() -> None:
        if not await current():
            raise RequestWithdrawn

    guard = recheck if activity is not None or reader or personal else None
    choice = await _decide(
        opportunity, router, snapshot.config.for_window(window), snapshot.persona.view, activity, now, guard,
        attention.for_choice(), reader, followup,
    )
    writing = choice is not None and choice.decision in {"draft", "recent"}
    block = await blocked(check_activity=True) if writing or guard else None
    choosing = personal or opportunity.reason_code in RECONSIDER_AT_DUE
    if choosing and not block and choice is None:
        # This decision has no tools, wording or external side effects.
        block = ShareDecision("暂未取得有效的联系决定，稍后重新考虑")
    if not block and not writing:
        decline = {
            "pass": CONTACT_DECLINED,
            "invalid": "未取得有效联系决定或可分享的内容",
        }.get(choice.decision) if choice else None
        async with session_scope() as session:
            await finish_generation(
                session, claim=claim, text=None, reconsider_at=choice.review_at if choice else None,
                decline_reason=decline,
            )
        return "failed" if choice is None or choice.decision == "invalid" else "cancelled"

    reply = None
    terminal = ""
    voice_allowed = True
    if not block:
        if choosing:
            async with session_scope() as db:
                if not await begin_followup_turn(db, claim=claim):
                    return "lost"
        wish, material, scoped = _initiative(
            opportunity, activity, replying_to_reader=reader is not None,
            recent=followup.latest if followup and choice and choice.decision == "recent" else None,
            minutes_since_remark=elapsed_minutes(followup.context) if followup else None,
        )
        if legacy_words and choice and choice.decision == "draft":
            material = json.dumps({"对方那时说": legacy_words}, ensure_ascii=False)
        turn_id, terminal, reply = await express(
            window=window, snapshot=snapshot, connector=connector, current=current,
            wish=wish, material=material, scoped=scoped, recheck_authorization=guard,
        )
        if reply and reply.chose_voice and not reply.incomplete:
            if invitation:
                voice_allowed = False
            else:
                audio_supported = connector is None or connector.capabilities().media_supported(Modality.audio)
                _, voice_allowed = await voice_help_for(window, snapshot, audio_supported)
        block = await blocked(check_activity=True)

    async with session_scope() as session:
        if block:
            result = await finish_generation(
                session, claim=claim, text=None, decline_reason=block.reason if block.terminal else None,
                reconsider_at=None if block.terminal else utcnow() + _TEMPORARY_HOLD,
                defer_reason=block.reason,
            )
        elif terminal == "turn.completed" and reply is not None and reply.incomplete:
            # Nothing has left this draft. Keep the actual failure separate
            # from a choice to stay silent or a delivery with an unknown outcome.
            result = await finish_generation(session, claim=claim, text=None, failure_reason=reply.incomplete)
        elif terminal == "turn.completed" and reply is not None and reply.text.strip():
            from ling.kernel.initiative import reply_binding

            result = await finish_generation(
                session, claim=claim, text=reply.text, modality="voice" if reply.chose_voice else "text",
                failure_reason=None if voice_allowed else _INVALID_EXPRESSION,
                turn_metadata={
                    **reply_binding(window, turn_id, watermark, reply),
                    **({"reader_revision": reader.revision} if reader else {}),
                    **({"followup_revision": followup.revision if followup else None} if personal and not reader else {}),
                },
            )
        else:
            result = await finish_generation(
                session, claim=claim, text=None,
                decline_reason="本轮没有面向对方的发言" if terminal == "turn.completed" else None,
            )
    return result


async def draft_bound_pending(
    *,
    actor_id: str,
    router: object,
    config: ConfigService,
    connector_for_window: Callable[[Window], Awaitable[ChannelConnector | None]],
    voice_help_for: Callable[[Window, RuntimeWindowSnapshot, bool], Awaitable[tuple[str, bool]]],
    interpret_draft: Callable[[str], tuple[str, str, bool]],
    express,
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
                optional_contact(),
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
            .order_by(
                func.coalesce(ProactiveOpportunity.last_gate_at, ProactiveOpportunity.created_at),
                ProactiveOpportunity.last_gate_at.is_not(None),
                ProactiveOpportunity.created_at, ProactiveOpportunity.id,
            )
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
            target = await _target(
                actor_id=actor_id, subject_id=claim.subject_id, pinned=pinned,
                dialogue=not row or row.reason_code != REASON_COMMITMENT_DUE,
                connector_for_window=connector_for_window,
            )
            if isinstance(target, ShareDecision):
                async with session_scope() as session:
                    await release_preparing(session, claim=claim)
                    row = await session.get(ProactiveOpportunity, opportunity_id)
                    if row and row.state == "candidate":
                        row.last_gate_at, row.last_gate_allowed = utcnow(), False
                        row.last_gate_reasons = [target.reason]
                continue
            window, connector = target
            selected_target = target_fingerprint(window)
            snapshot = await runtime_window_snapshot(config, window.id)
            activity: ActivityDraftInput | None = None
            async with session_scope() as session:
                row = await session.get(ProactiveOpportunity, opportunity_id)
                if row and row.reason_code in RECONSIDER_AT_DUE:
                    if not activity_input:
                        await release_preparing(session, claim=claim)
                        continue
                    decision = await activity_input(
                        session, row, now=utcnow(), policy=snapshot.config.dialogue,
                        persona=snapshot.resolved.persona_id.value,
                    )
                    if isinstance(decision, ShareDecision):
                        await release_preparing(session, claim=claim)
                        if row.state == "candidate":
                            row.last_gate_at, row.last_gate_allowed = utcnow(), False
                            row.last_gate_reasons = [decision.reason]
                            if decision.terminal:
                                row.state, row.rejected_reason = "rejected", decision.reason
                            else:
                                row.not_before = utcnow() + _TEMPORARY_HOLD
                        continue
                    activity = decision
                elif row and intent_source_ok is not None and not await intent_source_ok(session, row):
                    await release_preparing(session, claim=claim)
                    if row.state == "candidate":
                        row.state = "rejected"
                        row.rejected_reason = "原来想提起这件事的来源现在不可用"
                    continue
                elif row and private_followup(row) and (hold := await unavailable(session, row, utcnow())):
                    await release_preparing(session, claim=claim)
                    if row.state == "candidate":
                        row.last_gate_at, row.last_gate_allowed = utcnow(), False
                        row.last_gate_reasons = [hold.reason]
                        row.not_before = min(utcnow() + _TEMPORARY_HOLD, row.expires_at)
                    continue
                watermark = await _last_sequence(session, window.id)
                attention = None
                if row and row.reason_code != REASON_COMMITMENT_DUE:
                    attention = await current_attention(session, row.actor_id, utcnow())
                    if attention.resting:
                        await release_preparing(session, claim=claim)
                        if row.state == "candidate":
                            row.last_gate_at, row.last_gate_allowed = utcnow(), False
                            row.last_gate_reasons = ["当前在休息，稍后重新考虑"]
                            row.not_before = utcnow() + _TEMPORARY_HOLD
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

            persona = snapshot.persona.view
            if opportunity.reason_code == REASON_COMMITMENT_DUE:
                # A previously agreed reminder has its own wording contract and
                # must not become an optional conversation.
                can_play = connector is None or connector.capabilities().media_supported(Modality.audio)
                voice_hint, voice_allowed = await voice_help_for(window, snapshot, can_play)

                async def hint(_opportunity, _effective, text=voice_hint):
                    return text

                text = await draft_for(
                    None, opportunity=opportunity, router=router,
                    config_reader=FixedConfigReader(snapshot.config.for_window(window)),
                    persona=persona.decision_context("private", purpose="proactive", decision=False) if persona else "",
                    voice_help_for=hint,
                )
                content, modality, rejected = interpret_draft(text) if text else (None, "text", False)
                async with session_scope() as session:
                    result = await finish_generation(
                        session, claim=claim, text=content, modality=modality,
                        failure_reason=(
                            _INVALID_EXPRESSION if rejected or (modality == "voice" and not voice_allowed) else None
                        ),
                    )
                drafted += result == "ready"
                failed += result != "ready"
                continue

            result = await _generate(
                attention=attention,
                claim=claim, snapshot=snapshot, window=window, connector=connector, opportunity=opportunity,
                watermark=watermark, activity=activity, activity_input=activity_input, router=router, now=now,
                intent_source_ok=intent_source_ok, express=express, voice_help_for=voice_help_for, config=config,
            )
            drafted += result == "ready"
            failed += result not in {"ready", "deferred", "cancelled"}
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
