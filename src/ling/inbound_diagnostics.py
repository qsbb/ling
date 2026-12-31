"""Bounded operational evidence, not a transcript or source of dispatch decisions."""

from __future__ import annotations

import asyncio
import hashlib
import logging
import re
from datetime import UTC, datetime
from typing import Any, get_args

from sqlalchemy import delete, func, or_, select, text
from sqlalchemy.ext.asyncio import AsyncSession

from ling.contracts.inbound import MAX_PARTS, InboundStatus
from ling.contracts.v1 import EmojiLikeReceipt
from ling.infra.asr_jobs import AsrJob
from ling.infra.db import independent_session_scope
from ling.infra.group_limits import valid_limit
from ling.infra.models import (
    AttentionTicketRow,
    DeferredReply,
    DeliveryReceiptRow,
    IdempotencyKey,
    InboundDiagnostic,
    Message,
    Operation,
    PromptSnapshot,
    Window,
    utcnow,
)
from ling.logging_setup import log_buffer_stats
from ling.ops.diagnostics import ACTION_FAILURES, reason_text

logger = logging.getLogger(__name__)
HISTORY_LIMIT = 8
STATUSES = frozenset(get_args(InboundStatus))
# Only static enumerations are persisted, never vendor errors or a model's explanation.
GENERATION_FAILURES = {
    **ACTION_FAILURES,
    "model_first_response_timeout": "等待模型首次有效响应超时",
    "model_total_timeout": "模型请求超过整体时限",
    "global_quota_exhausted": "全局今日模型额度已用完",
    "quota_unavailable": "暂时无法核实今日用量",
    "group_route_changed": "群接收入口已变更，旧任务停止",
    "group_secondary": "其他接入负责本次参与，仅保存这份收件",
    "group_associated_sender": "关联账号在群里发言，仅保存这份收件",
    "group_paused": "本群已暂停自动参与",
    "group_before_switch": "发生在接管前或无法确认切换边界",
    "group_unavailable_target": "被点名的接入不可用",
    "group_unknown_quote": "无法核对被引用的原件",
    "group_ambiguous": "群原生点名信息不完整",
    "group_already_handled": "同一群事件已有处置记录",
    "group_quoted_command": "群聊动作重复了引用内容中的指令",
    "group_unoffered": "动作或对象不在本轮群聊菜单内",
    "group_input_changed": "本群有新消息，需按最新内容判断",
    "group_target_changed": "群聊目标或可见性已变化",
    "group_truncated": "群聊动作输出被截断",
    "group_unfinished_tool": "群聊工具调用没有完整结束",
    "group_tool_retry": "补选时提出了工具调用",
    "tool_stream_invalid": "工具调用未正常闭合",
}

REASONS = {
    **GENERATION_FAILURES,
    "unknown": "没有足够的处理记录",
    "pending_delivery_failed": "续发结束，未能确认完整送达",
    "group_poll_invalid_decision": "模型未返回有效群聊选择",
    "group_poll_expired": "群消息已过查看时效",
    "group_poll_cooldown": "等待群查看冷却结束",
    "group_poll_not_ready": "此时不便查看这个群",
    "group_selection_failed": "群聊参与选择暂未完成",
    "group_scene_changed": "群聊仍有新进展，留待下次查看",
    "group_listen": "看过，继续旁听",
    "group_wait": "看过，等待新进展",
    "group_leave": "看过，结束这次关注",
    "group_poll_watch": "已看过，暂时继续观察",
    "group_poll_retry": "群消息处理等待复查",
    "group_poll_not_selected": "本轮选的是批次里的另一条消息",
    "group_poll_pass": "本轮未选择回应",
    "group_reply_delivery_disabled": "群聊回复投递已关闭",
    "group_reply_config_unavailable": "未能读取群投递配置，未发送",
    "group_focus_shadow": "群聊试运行只记录选择，未发送",
    "group_reply_source_unavailable": "原群消息已不可用",
    "group_reply_web_visible": "回复已在 Web 可见，未取得平台回执",
    "group_reaction_unavailable": "渠道无法执行这项轻互动",
    "group_voice_unconfirmed": "语音未取得可验证的送达回执",
    "group_generation_timeout": "群回复生成超时",
    "inbound_processing": "已收到，正在处理",
    "private_action_retry": "私聊动作声明无效，正在重新生成",
    "group_action_retry": "群聊动作格式无效，正在重新生成",
    "identity_not_bound": "未绑定可接入身份",
    "asr_no_speech": "语音没有可识别的内容",
    "asr_expired": "语音转写已超时过期",
    "asr_processing": "正在转写语音",
    "asr_unknown": "未能确认转写结果",
    "asr_queued": "语音已排队等待转写",
    "asr_failed": "语音未能转写",
    "wake_source_unavailable": "先前消息已不可用",
    "awaiting_mention_text": "只有点名，等待补充正文",
    "media_without_description": "已登记媒体，尚无可读描述",
    "no_meaningful_text": "没有可处理的内容",
    "group_observe_only": "当前群消息仅允许观察",
    "group_focus_wait": "等待群注意力轮询",
    "group_attention_wait": "群消息暂未查看",
    "model_chose_silence": "模型明确选择不接话",
    "operation_unconfirmed": reason_text("operation_unconfirmed"),
    "self_recall_recalled": "已撤回自己的发言，未发送新回复",
    "self_recall_uncertain": "尝试撤回，平台结果未知",
    "self_recall_unsupported": "当前渠道不能撤回这条发言",
    "self_recall_expired": "撤回时限已过",
    "self_recall_not_found": "平台没有找到待撤回的发言",
    "self_recall_rejected": "未满足撤回条件，没有执行",
    "model_deferred": "模型选择稍后回复",
    "turn_checking": "正在核对本次回复的保存和送达结果",
    "turn_superseded": "原轮次已被替换",
    "turn_failed": "已核实原轮次生成失败",
    "turn_stopped": "原轮次已停止",
    "turn_cancelled": "原消息或接收目标已变化，取消续发",
    "turn_recall": "本轮处理的是撤回请求",
    "generation_timeout_pending_delivery": "生成超时，留待续发核对",
    "output_suppressed": "生成内容被发言仲裁拦下",
    "output_filtered": "输出清理后没有可发内容",
    "no_deliverable_output": "未生成可交付内容",
    "delivery_confirmed": "平台已确认送达",
    "delivery_partial": "平台只确认了部分投递",
    "delivery_uncertain": "投递结果不确定，未得到完整回执",
    "delivery_not_confirmed": "未能确认投递成功",
    "ticket_unavailable": "暂时无法查看，消息保持未读",
    "ticket_skip": "这次略过了该会话，消息保持未读",
    "ticket_leave": "这次决定先放下，消息保持未读",
    "ticket_later": "已安排稍后再看，消息保持未读",
    "ticket_mention": "群里有人找她，等待决定是否查看",
    "ticket_burst": "正在等待你说完",
    "ticket_followup": "收到补充，正在一起看",
    "delivery_interrupted": "已发部分获确认，收到补充后停止发送剩余内容",
    "ticket_urgent": "已排入立即查看",
    "ticket_busy": "暂时不便查看",
    "ticket_sleeping": "她在睡觉，消息仍在等待",
    "ticket_resting": "她在休息，消息仍在等待",
    "ticket_focus": "她正在专注做事",
    "ticket_errand": "她正在办事",
    "ticket_retry": "上次处理未完成，已排队重试",
    "ticket_exhausted": "重试次数用尽",
    "ticket_cancelled": "已无可处理的消息，等待取消",
    "ticket_closed": "票据已结束，但缺少最终处理证据",
    "ticket_claimed": "已开始复查消息",
    "defer_cancelled": "延后任务已取消",
    "defer_failed": "延后任务未能完成",
    "defer_fallback": "平台已确认送达兜底回复",
    "private_direct": "私聊直接对话",
    "clarify_no_text": "没有可读正文，需要澄清",
    "group_mentioned": "群里被点名",
    "group_thread_continuation": "延续群内对话",
    "group_no_meaningful_text": "群消息没有可处理正文",
    "group_identity_changed": "本群的角色身份已变化，停止发送旧回复",
    "group_budget_exceeded": "群内发言预算已用尽",
    "group_question_not_addressed": "泛问句没有指向她",
    "group_not_addressed": "本条群消息未指向她",
    "model_replied": "决定回复，尚不等于送达",
    "resting": "休息规则允许本次不回复",
    "access_denied": "出入许可不允许回应",
    "receiver_mismatch": "接收账号与当前接入不一致，未写入会话",
    "quiet_hours": "处于勿扰时段",
    "duplicate_event": "重复事件",
    "connector_unavailable": "连接器暂不可用",
    "group_target_to_other": "这句话是对别人说的",
    "poke_ignored": "本次戳一戳不回应",
    "poke_unavailable": "渠道不支持戳一戳",
    "repeat_already_claimed": "复读已由其他处理认领",
    "watch_topic": "等待话题后续",
    "join_watch": "加入正在观察的话题",
    "low_interest": "群参与策略未选择这条消息",
    "mention_others": "点名的是群内其他人",
    "provider_unavailable": "模型供应商不可用",
    "provider_timeout": "模型供应商响应超时",
    "provider_error": "模型调用未完成",
    "rate_limited": "模型供应商限流",
    "quota_exhausted": "模型配额用尽",
    "unauthorized": "模型供应商拒绝认证",
    "secret_missing": "缺少模型凭据",
    "unsupported_capability": "所需模型能力不可用",
    "config_invalid": "配置无效",
    "cancelled": "处理已取消",
    "internal": "内部处理失败",
    "inbound_conflict": "会话归属冲突，未处理",
    "inbound_processing_failed": "入站处理失败，可重新投递",
}
_SETTING_KEYS = frozenset(
    [
        "dialogue.direct_inbound_debug",
        "dialogue.reply_when_available",
        "dialogue.inbound_merge_enabled",
        "dialogue.group_attention_deferred",
        "dialogue.rest_may_skip",
        "dialogue.private_may_stay_silent",
        "dialogue.group_mention_requires_reply",
        "dialogue.group_reply_delivery_enabled",
        "dialogue.group_turn_budget",
        "onebot_defer_enabled",
    ]
)
_SOURCES = frozenset(
    ["global", "session", "instance", "window", "connector", "default", "fallback"]
)
_AT = ("platform_has_at", "platform_at_self", "mentions_actor", "directed")
_CHANNELS = frozenset(["onebot", "qqbot", "qq", "wechat", "bilibili", "stage", "desktop", "web"])


def _id(value: object, prefix: str) -> str | None:
    return (
        value if isinstance(value, str) and re.fullmatch(prefix + r"_[a-f0-9]{24}", value) else None
    )


def _digest(*parts: str) -> str:
    return "in_" + hashlib.sha256(b"\0".join(p.encode() for p in parts)).hexdigest()[:40]


def event_diagnostic_id(scope: str, event_id: str) -> str:
    return _digest("event", scope, event_id)


# A successful check can confirm silence, a stopped generation or a recall.
# Only a confirmed delivery may use the delivered phase.
_CHECKED_DECISIONS = {
    "replied": ("delivered", "delivery_confirmed"),
    "silence": ("model_silence", "model_chose_silence"),
    "deferred_by_floor": ("rule_skip", "output_suppressed"),
    "recall": ("model_silence", "turn_recall"),
    "stopped": ("rule_skip", "turn_stopped"),
    "failed": ("generation_failed", "turn_failed"),
    "deferred": ("waiting", "model_deferred"),
    **{name: ("model_silence", name) for name in REASONS if name.startswith("self_recall_")},
}


def _project_parts(phase: dict[str, Any]) -> None:
    """Keep explicit zero and absent counts distinct, including on legacy rows."""
    sent, total = phase.get("parts_sent"), phase.get("parts_total")
    if sent is None and total is None:
        return  # A whole-message receipt can exist without a segment plan.
    if (
        (sent is not None and (type(sent) is not int or not 0 <= sent <= MAX_PARTS))
        or (total is not None and (type(total) is not int or not 0 < total <= MAX_PARTS))
        or (sent is not None and total is not None and sent > total)
    ):
        phase.pop("parts_sent", None)
        phase.pop("parts_total", None)
    elif sent == total or phase["status"] != "delivered":
        return
    if phase["status"] == "delivered":
        phase.update(status="delivery_unknown", reason="delivery_uncertain")


def _phase(status: str, reason: str, moment: datetime, **details: Any) -> dict[str, Any]:
    phase: dict[str, Any] = {
        "at": moment.astimezone(UTC).isoformat(),
        "status": status if status in STATUSES else "unknown",
        "reason": reason if reason in REASONS else "unknown",
    }
    for key in (*_AT, "hard_rule"):
        if type(details.get(key)) is bool:
            phase[key] = details[key]
    for key in ("parts_sent", "parts_total"):
        if details.get(key) is not None:
            phase[key] = details[key]
    _project_parts(phase)
    for entry in (details.get("settings") or [])[:10]:
        if (
            isinstance(entry, dict)
            and entry.get("key") in _SETTING_KEYS
            and entry.get("source") in _SOURCES
            and (
                valid_limit(entry.get("value")) if entry["key"] == "dialogue.group_turn_budget"
                else type(entry.get("value")) is bool
            )
        ):
            phase.setdefault("settings", []).append(
                {k: entry[k] for k in ("key", "source", "value")}
            )
    if turn := _id(details.get("turn_id"), "turn"):
        phase["turn_id"] = turn
    due = details.get("next_check_at")
    if status == "waiting" and isinstance(due, datetime) and due.tzinfo is not None:
        phase["next_check_at"] = due.astimezone(UTC).isoformat()
    return phase


async def publish_inbound(
    *,
    scope: str = "",
    event_id: str = "",
    channel: str,
    is_group: bool | None,
    message_ids: tuple[str, ...] = (),
    status: str,
    reason: str,
    observed_at: datetime | None = None,
    ticket_id: str | None = None,
    defer_id: str | None = None,
    pending_id: str | None = None,
    asr_id: str | None = None,
    **details: Any,
) -> None:
    """After the business commit only. An unavailable diagnostics store cannot undo delivery."""
    moment = observed_at or utcnow()
    try:
        async with asyncio.timeout(1.5), independent_session_scope() as session:
            await _write(
                session,
                scope,
                event_id,
                message_ids,
                channel,
                is_group,
                ticket_id,
                defer_id,
                pending_id,
                asr_id,
                _phase(status, reason, moment, **details),
                moment,
            )
    except Exception as exc:
        logger.warning("入站诊断未保存（%s）", type(exc).__name__)


async def _write(
    session: AsyncSession,
    scope: str,
    event_id: str,
    source_ids: tuple[str, ...],
    channel: str,
    is_group: bool | None,
    ticket: str | None,
    deferred: str | None,
    pending: str | None,
    asr: str | None,
    phase: dict[str, Any],
    moment: datetime,
) -> None:
    cap = log_buffer_stats().capacity
    ids = list(dict.fromkeys(i for i in source_ids if _id(i, "msg")))[-cap:]
    event_key = event_diagnostic_id(scope, event_id) if scope and event_id else None
    if not ids and not event_key:
        return
    # The cap, source-to-event binding and per-message history are one short transaction.
    # No prompt/model/platform work happens under this lock.
    await session.execute(text("SELECT pg_advisory_xact_lock(710238175290)"))
    rows = list(
        await session.scalars(
            select(InboundDiagnostic).where(
                or_(InboundDiagnostic.id == event_key, InboundDiagnostic.message_id.in_(ids))
            )
        )
    )
    by_msg = {r.message_id: r for r in rows if r.message_id}
    by_event = next((r for r in rows if r.id == event_key), None)
    targets: list[str | None] = list(ids) if ids else [None]
    for i, msg in enumerate(targets):
        last = i == len(targets) - 1
        row = by_msg.get(msg) if msg else by_event
        if (
            row is not None
            and msg
            and last
            and event_key
            and row.id == _digest("local", msg)
            and (by_event is None or by_event.message_id is None)
        ):
            # The worker can finish after the business commit but before this
            # initial intake observation. Promote the *local-only* alias to the
            # canonical raw-log link; never merge two independently bound events.
            if by_event is not None:
                row.phases = [*row.phases, *by_event.phases]
                row.updated_at = max(row.updated_at, by_event.updated_at)
                await session.delete(by_event)
                await session.flush()  # free canonical PK before promotion
            row.id = event_key
        if row is None and last and by_event and by_event.message_id in (None, msg):
            row = by_event
        if row is None:
            key = (
                event_key
                if last and event_key and by_event is None
                else _digest("local", msg or "")
            )
            row = InboundDiagnostic(
                id=key,
                channel=channel if channel in _CHANNELS else "other",
                is_group=is_group,
                message_id=msg,
                phases=[],
                updated_at=moment,
            )
            session.add(row)
        elif msg and not row.message_id:
            row.message_id = msg
        previous = list(row.phases)
        incoming = dict(phase)
        # @ evidence belongs to the individual source, never copy the last sender's to a batch.
        if not last:
            for name in _AT:
                incoming.pop(name, None)
        phases = sorted([*previous, incoming], key=lambda item: item["at"])
        evidence: dict[str, bool] = {}
        history: list[dict[str, Any]] = []
        for item in phases:
            evidence.update({k: item[k] for k in _AT if k in item})
            item = {**evidence, **item}
            if history and {k: v for k, v in item.items() if k != "at"} == {
                k: v for k, v in history[-1].items() if k != "at"
            }:
                continue
            history.append(item)
        row.phases = history[-(HISTORY_LIMIT + 1) :]
        if moment >= row.updated_at:
            row.updated_at = moment
            if ticket and _id(ticket, "atk"):
                row.ticket_id = ticket
            if _id(deferred, "dfr_turn"):
                row.defer_id = deferred
            if _id(pending, "op"):
                row.pending_id = pending
            if _id(asr, "asr"):
                row.asr_id = asr
    await session.flush()
    trim = (
        select(InboundDiagnostic.id)
        .order_by(InboundDiagnostic.updated_at.desc(), InboundDiagnostic.id.desc())
        .offset(cap)
    )
    await session.execute(delete(InboundDiagnostic).where(InboundDiagnostic.id.in_(trim)))


def _public_phase(raw: dict[str, Any]) -> dict[str, Any]:
    # Reapply the same allowlist when reading historical records. In particular
    # never let a stale reason label, a free-form detail or a boolean count out.
    details = {k: raw[k] for k in (*_AT, "hard_rule", "turn_id", "settings", "parts_sent", "parts_total") if k in raw}
    if due := raw.get("next_check_at"):
        details["next_check_at"] = datetime.fromisoformat(due)
    return _phase(raw.get("status", "unknown"), raw.get("reason", "unknown"),
                  datetime.fromisoformat(raw["at"]), **details)


def _label(phase: dict[str, Any]) -> dict[str, Any]:
    return {**phase, "reason_label": REASONS.get(phase["reason"], REASONS["unknown"])}


async def _part_receipts(
    session: AsyncSession, phases: list[dict[str, Any]]
) -> dict[tuple[str, int], tuple[int, bool, datetime]]:
    """Batch once, but count each ordinal only for plans that actually include it."""
    keys: dict[str, set[tuple[str, int]]] = {}
    for current in phases:
        turn, total = current.get("turn_id"), current.get("parts_total")
        if (
            current["status"] in {"send_failed", "delivery_unknown"}
            and turn
            and isinstance(total, int)
            and 0 < total <= 32
        ):
            for ordinal in range(1, total + 1):
                keys.setdefault(f"plan_{turn}:{ordinal}", set()).add((turn, total))
    if not keys:
        return {}
    found = (
        await session.execute(
            select(
                IdempotencyKey.key,
                DeliveryReceiptRow.state,
                DeliveryReceiptRow.observed_at,
            )
            .join(Operation, Operation.id == IdempotencyKey.result_ref)
            .join(DeliveryReceiptRow, DeliveryReceiptRow.operation_id == Operation.id)
            .where(
                IdempotencyKey.scope == "delivery_part",
                IdempotencyKey.key.in_(keys),
                Operation.kind == "delivery",
                or_(
                    (Operation.state == "succeeded")
                    & DeliveryReceiptRow.state.in_(["sent", "delivered"]),
                    (Operation.state == "failed")
                    & DeliveryReceiptRow.state.in_(["failed", "unsupported"]),
                ),
            )
            .distinct(IdempotencyKey.key)
            .order_by(IdempotencyKey.key, DeliveryReceiptRow.observed_at.desc())
        )
    ).all()
    result: dict[tuple[str, int], tuple[int, bool, datetime]] = {}
    for key, state, observed in found:
        for plan in keys[key]:
            count, failed, latest = result.get(plan, (0, False, observed))
            result[plan] = (
                count + int(state in {"sent", "delivered"}),
                failed or state in {"failed", "unsupported"},
                max(latest, observed),
            )
    return result


async def _emoji_receipts(session: AsyncSession, turns: set[str]) -> dict[str, list[dict]]:
    """只有首段会携带轻互动。按投递计划批量核对，旧版的动作列表没有独立结果。"""
    keys = {f"plan_{turn}:1": turn for turn in turns}
    result = {}
    for key, raw, legacy in await session.execute(
        select(IdempotencyKey.key, Operation.payload["emoji_likes"], Operation.payload["delivered_actions"])
        .join(Operation, Operation.id == IdempotencyKey.result_ref)
        .where(
            IdempotencyKey.scope == "delivery_part", IdempotencyKey.key.in_(keys),
            Operation.kind == "delivery", Operation.payload["channel"].as_string() == "onebot",
        )
    ):
        likes = []
        for value in raw if isinstance(raw, list) else ():
            try:
                likes.append(EmojiLikeReceipt.model_validate(value).model_dump(exclude_none=True))
            except ValueError:
                continue
        if not likes and isinstance(legacy, list) and any(isinstance(a, dict) and "emoji_id" in a for a in legacy):
            likes.append({"status": "uncertain"})
        if likes:
            result[keys[key]] = likes
    return result


_PUBLIC_TOOLS = ("web.search", "qq_send_msg", "qq_delete_msg", "qq_messages_current_objects",
                 "qqbot_c2c_reply", "qqbot_recall_own", "qqbot_objects",
                 "knowledge.search", "clock.now", "message.recall", "media.watch_video")
_RECEIPT_STATES = ("succeeded", "failed", "unknown", "denied", "observed", "submitted",
                   "awaiting_confirmation", "needs_confirmation", "timeout", "unsupported")


def _tool_summary(evidence: dict) -> dict:
    """Strict projection for log readers, independent of the full prompt access policy."""
    eligible = evidence.get("offered", evidence.get("eligible"))
    offered = [name for name in _PUBLIC_TOOLS if isinstance(eligible, list) and name in eligible]
    executed = []
    raw = evidence.get("executed")
    for run in raw[:32] if isinstance(raw, list) else ():
        if not isinstance(run, dict):
            continue
        name, state = run.get("tool_id"), run.get("outcome")
        item = {"tool_id": name if name in _PUBLIC_TOOLS else "other",
                "outcome": state if state in _RECEIPT_STATES else "unknown"}
        if name == "web.search":
            if run.get("source") in ("brave", "browser", "bilibili"):
                item["source"] = run["source"]
            if run.get("search_state") in ("empty", "open", "unreadable", "limited"):
                item["search_state"] = run["search_state"]
        elif name in ("qq_send_msg", "qqbot_c2c_reply"):
            for part in ("send", "recall"):
                if run.get(part) in _RECEIPT_STATES:
                    item[part] = run[part]
        executed.append(item)
    gate = evidence.get("gate")
    if gate not in ("switch_off", "emergency_stop", "no_registry", "profile_not_wired",
                    "kind_has_no_native_tools", "adapter_not_implemented", "no_model_tools"):
        gate = None
    return dict(gate=gate, offered=offered, executed=executed, rejected=bool(evidence.get("rejected")),
                truncated=bool(evidence.get("truncated")) or (isinstance(raw, list) and len(raw) > 32))


async def recent_inbound(
    session: AsyncSession, limit: int, *, entry_id: str | None = None, message_id: str | None = None,
    onebot_origin: tuple[str, str] | None = None,
) -> dict[str, Any]:
    query = select(InboundDiagnostic)
    if onebot_origin:
        actor, instance = onebot_origin
        sources = select(Message.id).join(Window, Message.window_id == Window.id).where(
            Window.actor_id == actor, Window.channel == "onebot", Window.origin_status == "known",
            Window.origin_scope == "onebot", Window.origin_instance_id == instance,
            Message.role == "user", Message.recovery_record_only.is_(False),
        )
        query = query.where(InboundDiagnostic.channel == "onebot", InboundDiagnostic.message_id.in_(sources))
    if entry_id:
        query = query.where(InboundDiagnostic.id == entry_id)
    if message_id:
        target = (await session.execute(select(Message.role, Message.window_id, Message.turn_id).where(
            Message.id == message_id, Message.retracted_at.is_(None), Message.recovery_record_only.is_(False)
        ))).one_or_none()
        if target and target.role == "user":
            query = query.where(InboundDiagnostic.message_id == message_id)
        elif target and target.role == "actor" and target.turn_id:
            # A single reply can address several inbound messages. Match actual turn and window only.
            query = query.join(Message, Message.id == InboundDiagnostic.message_id).where(
                Message.window_id == target.window_id, Message.role == "user", Message.retracted_at.is_(None),
                Message.recovery_record_only.is_(False), or_(
                    InboundDiagnostic.phases[-1]["turn_id"].as_string() == target.turn_id,
                    InboundDiagnostic.defer_id.in_(select(DeferredReply.id).where(
                        DeferredReply.state == "delivered", DeferredReply.delivered_turn_id == target.turn_id)),
                ))
        else:
            return dict(items=[], capacity=log_buffer_stats().capacity, history_limit=HISTORY_LIMIT)
    rows = list(
        await session.scalars(
            query.order_by(InboundDiagnostic.updated_at.desc(), InboundDiagnostic.id.desc()).limit(
                limit
            )
        )
    )
    if not rows:
        return dict(items=[], capacity=log_buffer_stats().capacity, history_limit=HISTORY_LIMIT)
    # Only actual stored sources have identity. Never infer it from time or channel.
    # Window over the bounded projection before applying the page/entry filter.
    grouping = [Message.window_id, Message.sender_subject_id]
    order = [Message.sequence, Message.id]
    neighbours = select(
        InboundDiagnostic.id,
        func.lag(InboundDiagnostic.id).over(partition_by=grouping, order_by=order).label("prev"),
        func.lead(InboundDiagnostic.id).over(partition_by=grouping, order_by=order).label("nxt"),
    ).join(Message, Message.id == InboundDiagnostic.message_id).where(
        Message.role == "user", Message.sender_subject_id.is_not(None),
        Message.sender_subject_id != "", Message.retracted_at.is_(None),
        Message.recovery_record_only.is_(False),
    ).subquery()
    pairs = {n.id: (n.prev, n.nxt) for n in await session.execute(
        select(neighbours).where(neighbours.c.id.in_([r.id for r in rows]))
    )}
    tickets = {
        t.id: t
        for t in (
            await session.execute(
                select(
                    AttentionTicketRow.id,
                    AttentionTicketRow.state,
                    AttentionTicketRow.due_at,
                    AttentionTicketRow.wait_context,
                    AttentionTicketRow.wait_reason,
                    AttentionTicketRow.group_address,
                    AttentionTicketRow.last_error.in_(("no_visible_messages", "ticket_source_changed")).label("withdrawn"),
                    AttentionTicketRow.last_error.is_not(None).label("errored"),
                    AttentionTicketRow.updated_at,
                ).where(AttentionTicketRow.id.in_([r.ticket_id for r in rows if r.ticket_id]))
            )
        ).all()
    }
    defers = {
        d.id: d
        for d in (
            await session.execute(
                select(
                    DeferredReply.id,
                    DeferredReply.state,
                    DeferredReply.reason,
                    DeferredReply.delivery_target["window_ref"]
                    .as_string()
                    .is_not(None)
                    .label("external"),
                    DeferredReply.updated_at,
                    DeferredReply.fallback_used,
                    DeferredReply.delivered_turn_id,
                ).where(DeferredReply.id.in_([r.defer_id for r in rows if r.defer_id]))
            )
        ).all()
    }
    pending = {
        op.id: op
        for op in (
            await session.execute(
                select(
                    Operation.id,
                    Operation.kind,
                    Operation.state,
                    Operation.detail,
                    Operation.payload["turn_id"].as_string().label("turn_id"),
                    Operation.updated_at,
                ).where(
                    Operation.kind.in_(("delivery.pending", "turn.checking")),
                    Operation.id.in_([r.pending_id for r in rows if r.pending_id]),
                )
            )
        ).all()
    }
    asr_ids = [r.asr_id for r in rows if r.asr_id and r.phases[-1]["reason"] == "asr_queued"]
    jobs = (
        {
            j.id: j
            for j in (
                await session.execute(
                    select(AsrJob.id, AsrJob.state, AsrJob.updated_at).where(AsrJob.id.in_(asr_ids))
                )
            ).all()
        }
        if asr_ids
        else {}
    )
    latest = [_public_phase(row.phases[-1]) for row in rows]
    receipts = await _part_receipts(session, latest)
    items = []
    for row, current in zip(rows, latest, strict=True):
        history = [_public_phase(phase) for phase in row.phases[:-1]]
        overlay: dict[str, Any] | None = None
        ticket = tickets.get(row.ticket_id) if row.ticket_id else None
        defer = defers.get(row.defer_id) if row.defer_id else None
        op = pending.get(row.pending_id) if row.pending_id else None
        turn = current.get("turn_id")
        if op and current["reason"] == "turn_checking" and op.turn_id != turn:
            op = None
        if op and op.kind == "turn.checking" and current["reason"] == "turn_checking":
            if op.state == "cancelled":
                reason = "turn_superseded" if op.detail == "turn_superseded" else "turn_cancelled"
                overlay = _phase("rule_skip", reason, op.updated_at, turn_id=turn)
            elif op.state == "succeeded" and op.detail in _CHECKED_DECISIONS:
                status, reason = _CHECKED_DECISIONS[op.detail]
                overlay = _phase(status, reason, op.updated_at, turn_id=turn)
        elif (
            op and op.kind == "delivery.pending"
            and current["reason"] in {"generation_timeout_pending_delivery", "turn_checking"}
            and op.state in {"succeeded", "failed"}
        ):
            overlay = _phase(
                "delivered" if op.state == "succeeded" else "send_failed",
                "delivery_confirmed" if op.state == "succeeded" else "pending_delivery_failed",
                op.updated_at,
                turn_id=turn,
            )
        elif (
            current["status"] in {"send_failed", "delivery_unknown"}
            and turn
            and (total := current.get("parts_total"))
            and (receipt := receipts.get((turn, total)))
        ):
            confirmed, failed, at = receipt
            if confirmed == total:
                overlay = _phase(
                    "delivered",
                    "delivery_confirmed",
                    at,
                    turn_id=turn,
                    parts_sent=confirmed,
                    parts_total=total,
                )
            elif failed and current["status"] == "delivery_unknown":
                confirmed = max(confirmed, current.get("parts_sent", 0))
                overlay = _phase(
                    "send_failed",
                    "delivery_partial" if confirmed else "delivery_not_confirmed",
                    at,
                    turn_id=turn,
                    parts_sent=confirmed,
                    parts_total=total,
                )
            elif confirmed > current.get("parts_sent", 0):
                overlay = _phase(
                    current["status"],
                    "delivery_partial",
                    at,
                    turn_id=turn,
                    parts_sent=confirmed,
                    parts_total=total,
                )
        job = jobs.get(row.asr_id) if row.asr_id else None
        if job:
            transition = {
                "no_speech": ("rule_skip", "asr_no_speech"),
                "unintelligible": ("processing_failed", "asr_no_speech"),
                "expired": ("processing_failed", "asr_expired"),
                "cancelled": ("rule_skip", "cancelled"),
                "unknown": ("unknown", "asr_unknown"),
                "failed": ("processing_failed", "asr_failed"),
                "running": ("processing", "asr_processing"),
            }.get(job.state)
            if transition:
                overlay = _phase(*transition, job.updated_at)
        if not overlay and current["status"] == "waiting" and defer:
            if defer.state == "delivered":
                overlay = _phase(
                    "delivered" if defer.external else "delivery_unknown",
                    ("delivery_confirmed" if defer.external else "delivery_uncertain"),
                    defer.updated_at,
                    turn_id=defer.delivered_turn_id,
                )
            elif defer.state == "failed":
                defer_reason = defer.reason or ""
                if defer_reason == "voice_not_delivered" or defer_reason.startswith("delivery_"):
                    failure = "send_failed"
                elif defer_reason.startswith(("no_text:", "model:", "router")):
                    failure = "generation_failed"
                else:
                    failure = "processing_failed"
                overlay = _phase(failure, "defer_failed", defer.updated_at)
            elif defer.state == "cancelled":
                overlay = _phase("rule_skip", "defer_cancelled", defer.updated_at)
            elif defer.state == "uncertain":
                overlay = _phase("delivery_unknown", "delivery_uncertain", defer.updated_at)
            elif defer.reason in {"turn_checking", "turn_dispatching"}:
                overlay = _phase("waiting", "turn_checking", defer.updated_at)
            elif defer.state == "claimed":
                overlay = _phase("processing", "inbound_processing", defer.updated_at)
        elif (
            not overlay
            and current["status"] == "waiting"
            and ticket
            and current["reason"]
            not in {"turn_checking", "generation_timeout_pending_delivery", "asr_queued", "model_deferred"}
        ):
            if ticket.state == "pending" and ticket.wait_context:
                reason = f"ticket_{ticket.wait_reason}"
                overlay = _phase(
                    "waiting", reason if reason in REASONS else "ticket_unavailable", ticket.updated_at,
                    settings=current.get("settings"),
                )
            elif ticket.state == "pending":
                if not ticket.group_address or ticket.errored:
                    current = {**current, "next_check_at": ticket.due_at.astimezone(UTC).isoformat()}
            elif ticket.state == "claimed":
                overlay = _phase("processing", "ticket_claimed", ticket.updated_at)
            elif ticket.state == "cancelled":
                # A cancelled lease may have been merged, not actually dropped.
                reason = "ticket_cancelled" if ticket.withdrawn else "ticket_closed"
                overlay = _phase(
                    "rule_skip" if reason == "ticket_cancelled" else "unknown",
                    reason,
                    ticket.updated_at,
                )
            else:
                overlay = _phase("unknown", "ticket_closed", ticket.updated_at)
        elif (
            not overlay
            and ticket
            and ticket.state == "pending"
            and ticket.errored
            and current["status"] in {"delivery_unknown", "send_failed", "processing_failed", "provider_failed"}
        ):
            overlay = _phase(
                "waiting", "ticket_retry", ticket.updated_at, next_check_at=ticket.due_at
            )
        if overlay:
            history = [*history, current][-HISTORY_LIMIT:]
            current = {**{k: current[k] for k in _AT if k in current}, **overlay}
        items.append(
            dict(
                id=row.id,
                channel=row.channel,
                is_group=row.is_group,
                **(dict(previous_id=pairs[row.id][0], next_id=pairs[row.id][1])
                   if row.id in pairs else {}),
                current=_label(current),
                history=[_label(p) for p in history],
            )
        )
    turns = {i["current"]["turn_id"] for i in items if i["current"].get("turn_id")}
    if turns:
        qq_turns = {i["current"]["turn_id"] for i in items if i["channel"] == "onebot" and i["current"].get("turn_id")}
        likes = await _emoji_receipts(session, qq_turns) if qq_turns else {}
        reports = {turn: _tool_summary(evidence) for turn, evidence in await session.execute(
            select(PromptSnapshot.turn_id, PromptSnapshot.payload["tool_evidence"]).where(
                PromptSnapshot.turn_id.in_(turns), PromptSnapshot.expires_at > utcnow(),
                PromptSnapshot.size_bytes > 0, PromptSnapshot.payload["scrubbed"].as_boolean().is_not(True),
            )) if isinstance(evidence, dict)}
        for item in items:
            if item["channel"] == "onebot" and (actions := likes.get(item["current"].get("turn_id"))):
                item["emoji_likes"] = actions
            if report := reports.get(item["current"].get("turn_id")):
                item["tools"] = report
    return dict(items=items, capacity=log_buffer_stats().capacity, history_limit=HISTORY_LIMIT)
