"""Content-free diagnostic events shared by service, adapter and worker boundaries."""

from __future__ import annotations

import hashlib
import logging
import math
import re
from collections.abc import Iterator
from contextlib import contextmanager, suppress
from datetime import datetime
from typing import Any

from ling.infra.diagnostic_context import (
    current as current,
)
from ling.infra.diagnostic_context import (
    current_operation as current_operation,
)
from ling.infra.diagnostic_context import (
    current_trace as current_trace,
)
from ling.infra.diagnostic_context import (
    diagnostic_scope,
)
from ling.logging_setup import logging_context, new_trace_id
from ling.ops.transport import http_problem

logger = logging.getLogger("ling.diagnostics")
# Persist the whole lifecycle even when the console only prints warnings.
logger.setLevel(logging.INFO)
new_ref = new_trace_id
BOOT_ID = new_ref()
DOMAINS = frozenset(
    [
        "model",
        "tool",
        "speech",
        "media",
        "memory",
        "platform",
        "task",
        "service",
        "maintenance",
        "activity",
        "dialogue",
        "api",
    ]
)
ACTIONS = {
    "candidate": "模型候选",
    "request": "模型请求",
    "probe": "模型连接检查",
    "embed": "文本向量化",
    "rerank": "检索重排",
    "recall": "记忆召回",
    "mcp": "外部工具",
    "invoke": "对话工具",
    "asr": "语音识别",
    "tts": "语音合成",
    "download": "媒体下载",
    "describe": "媒体识别",
    "periodic": "周期任务",
    "outbox": "后台队列",
    "worker": "后台服务",
    "embedding_backfill": "记忆向量补算",
    "memory_consolidate": "睡眠期记忆整理",
    "gist_consolidate": "整理经历",
    "memory_purge": "记忆清理",
    "graph_rebuild": "记忆星图重建",
    "media_describe": "媒体描述",
    "video_read": "视频读取",
    "private_action": "私聊动作核对",
    "group_decision": "群聊参与选择",
    "activity_decision": "自主活动决策",
    "activity_tool": "自主活动工具",
    "schedule_outline": "日程生成",
    "backup": "创建备份",
    "restore": "恢复备份",
    "update": "服务更新",
    "update_check": "检查更新",
    "inbound": "消息处理",
    "transport": "连接核验",
    "send": "平台发送",
    "ws": "平台连接",
    "manual_send": "手动发信",
    "http": "接口请求",
    "delivery": "平台投递",
    "startup": "服务启动",
    "shutdown": "服务停止",
    "runtime": "运行记录",
    "connection": "平台连接",
    "reconcile": "回执核对",
    "ensure_cursor": "补建群查看计划",
}
OUTCOMES = {
    "observed": "已记录",
    "started": "已开始",
    "succeeded": "成功",
    "failed": "失败",
    "unknown": "结果未知",
    "skipped": "已跳过",
    "denied": "未获准",
    "degraded": "已降级",
    "retrying": "等待重试",
    "recovered": "已恢复",
    "partial": "部分完成",
    "cancelled": "已取消",
    "waiting": "等待处理",
    "queued": "已排队",
    "running": "执行中",
}
FAILURES = frozenset({"failed", "unknown", "degraded", "retrying", "partial"})
CALL_ACTIONS = frozenset(
    [
        "candidate",
        "request",
        "probe",
        "embed",
        "rerank",
        "mcp",
        "invoke",
        "asr",
        "tts",
        "download",
        "describe",
        "send",
        "manual_send",
        "transport",
        "delivery",
    ]
)
ACTION_FAILURES = {
    "private_action_format": "私聊动作声明格式或组合无效",
    "private_action_code": "私聊动作码与本次请求不匹配",
    "private_action_unoffered": "动作或对象不在本轮私聊菜单内",
    "private_action_truncated": "私聊动作声明被截断",
    "private_action_target_changed": "私聊动作的目标已撤回或不可见",
    "private_action_tool_retry": "重新选择私聊动作时返回了工具调用，未执行",
    "private_unfinished_tool": "私聊工具调用没有完整结束",
    "group_format": "群聊动作格式无效",
}
_GROUP_FORMAT = {
    "empty": "缺少内容或分段为空",
    "missing": "未以群聊标签开头",
    "json": "重选结果不是有效的单项选择",
    "multiple": "重复声明回复",
    "unclosed": "动作标签未闭合",
    "trailing": "回复结束后仍有内容",
    "nested": "正文中混入动作标记",
    "combination": "标签、参数或动作组合无效",
}
_REASONS = {
    **ACTION_FAILURES,
    "invalid_model_output": "模型输出未通过格式校验",
    "authentication": "服务拒绝认证，请核对凭据",
    "invalid_request": "服务未接受请求参数",
    "invalid_audio": "无法解码音频",
    "too_large": "媒体大小或时长超出限制",
    "no_speech": "音频中未检测到人声",
    "unintelligible": "未取得有效转写文字",
    "protocol": "服务返回格式异常",
    "unsupported_capability": "不支持所需能力",
    "unavailable": "服务暂不可用",
    "timeout": "等待响应超时",
    "forbidden": "没有执行权限",
    "not_found": "未找到所需资源",
    "config_invalid": "配置未通过校验",
    "delivery_uncertain": "平台回执未确认",
    "delivery_timeout": "发送超时，平台回执待核对",
    "account_offline": "平台已报告账号离线",
    "login_failed": "登录账号核验失败",
    "role_unsupported": "当前连接不支持所需接口",
    "account_pending": "登录账号等待确认",
    "connection_pending": "连接尚未就绪",
    "instance_disabled": "实例已停用",
    "instance_missing": "实例不存在",
    "push_disabled": "实例未开启主动推送",
    "push_permission": "未取得主动推送许可",
    "reply_expired": "回复时限已过",
    "reply_exhausted": "回复次数已用尽",
    "reply_missing": "缺少可用的原消息",
    "model_timeout": "等待模型响应超时",
    "video_unreadable": "视频文件不可读",
    "authorization_revoked": "原授权已失效",
    "frame_too_large": "平台返回的数据过大",
    "group_missing_label": "未给出参与标签，已请求重新选择",
    "group_quoted_command": "参与选择重复了引用内容中的动作",
    "group_unoffered": "所选动作或对象不在本轮菜单内",
    "group_input_changed": "本群有新消息，需按最新内容判断",
    "group_target_changed": "原件、可见性或动作对象已变化",
    "group_truncated": "参与选择输出被截断",
    "group_unfinished_tool": "工具调用没有完整结束",
    "tool_stream_invalid": "工具调用未正常闭合",
    "group_tool_retry": "补选时提出了工具调用",
    "group_generation_failed": "参与选择请求失败",
    "group_listen": "选择旁听",
    "group_silent": "选择沉默",
    "group_wait": "选择稍后再看",
    "group_leave": "选择离开",
    "group_speak": "选择发言",
    "group_react": "选择互动",
    "media_address_missing": "缺少可下载的媒体地址",
    "media_channel_unavailable": "来源渠道不可用，未发起下载",
    "media_host_denied": "媒体来源域名不在允许范围内",
    "media_port_denied": "媒体来源端口不受支持",
    "media_oversize": "媒体大小超过上限",
    "media_http_error": "媒体下载请求未成功",
    "download_error": "下载失败",
    "download_timeout": "下载超时",
    "media_ref_unavailable": "媒体引用不可用",
    "empty_media": "未收到媒体内容",
    "access_denied": "访问未获授权",
    "video_fallback": "已改用备用视频处理方式",
    "vector_unavailable": "向量检索不可用",
    "rank_unavailable": "重排服务不可用",
    "no_scores": "没有可用评分",
    "no_hits": "未找到匹配项",
    "awaiting_confirmation": "等待授权确认",
    "authorization_confirmed": "已授权",
    "manually_confirmed": "已人工解除更新限制，安装结果待核实",
    "option_rejected": "请求参数未获支持",
    "fallback": "已切换备用方案",
    "text_fallback": "已改用文字",
    "queue_timeout": "排队超时",
    "tool_error": "工具执行错误",
    "request_error": "请求出现异常",
    "login_unconfirmed": "无法核对登录账号",
    "invalid_configuration": "连接配置未通过检查",
    "stopped": "已停止",
    "inbound_processing_failed": "处理消息时发生异常",
    "cursor_present": "本次核验时查看计划存在",
    "cursor_missing": "本次核验时未找到查看计划",
    "purge_failed": "清理失败，等待重新检查",
    "tombstone_not_found": "清理记录不存在",
    "host_job_failed": "宿主任务失败",
    "invalid_archive": "备份文件无效",
    "archive_write_failed": "备份文件写入失败",
    "archive_missing": "缺少备份文件",
    "schema_unavailable": "数据库版本检查未通过",
    "queue_acknowledged": "队列已确认",
    "job_missing": "任务记录缺失",
    "lease_lost": "租约已失效",
    "lease_reclaimed": "重新认领",
    "handler_missing": "处理器未注册",
    "handler_failed": "任务处理失败",
    "retry_exhausted": "重试已用尽",
    "ack_unconfirmed": "队列确认结果未知",
    "worker_interrupted": "执行中断",
    "poll_failed": "轮询失败",
    "embedding_unavailable": "向量服务未就绪",
    "embedding_input_rejected": "向量服务拒绝了单条输入，已跳过并保留重试",
    "embedding_batch_rejected": "向量服务拒绝了整批输入，下次将缩小批次",
    "embedding_failed": "向量请求失败，等待下次补算",
    "embedding_store_failed": "向量结果写入失败",
    "no_candidates": "无待补数据",
    "eligibility_changed": "可写入范围已变化",
    "consolidation_failed": "整理失败",
    "graph_rebuild_failed": "星图重建失败",
    "decision_unavailable": "暂未获得有效决定",
    "chosen_rest": "选择休息",
    "backup_executor_unavailable": "备份程序未就绪",
    "task_busy": "已有执行中任务",
    "rollback_verified": "已核对回退到原版本",
    "connect_timeout": "连接超时",
    "read_timeout": "等待响应超时",
    "write_timeout": "写入请求超时",
    "pool_timeout": "等待可用连接超时",
    "connect_error": "连接失败",
    "network_error": "网络错误",
    "group_observe_only": "群消息仅允许观察，不触发回复",
    "group_focus_wait": "等待群聊查看",
    "group_attention_wait": "等待群聊查看",
    "slot_busy": "时段开始时仍在忙，等待空闲",
    "slot_unavailable": "时段选择暂时没有可用模型",
    "slot_no_decision": "本次未取得有效的时段选择，稍后再考虑",
    "slot_interrupted": "决定期间注意力已改变，等待重新选择",
    "model_chose_silence": "已选择不回复",
    "operation_unconfirmed": "未能核实本轮独立消息请求，未执行",
    "operation_not_requested": "本轮未要求另行发送，按普通对话继续",
    "model_deferred": "已选择稍后回复",
    "provider_timeout": "模型请求超时",
    "model_first_response_timeout": "等待模型首次有效响应超时",
    "model_total_timeout": "模型请求超过整体时限",
    "context_window_exceeded": "上下文窗口不足",
    "group_generation_timeout": "回复生成超时",
    "generation_timeout_pending_delivery": "生成超时，等待续发核对",
    "provider_error": "模型调用失败",
    "provider_unavailable": "模型服务不可用",
    "no_deliverable_output": "没有可发送的内容",
    "output_filtered": "生成结果已过滤",
    "output_suppressed": "生成结果已拦下",
    "unauthorized": "鉴权未通过",
    "quota_exhausted": "额度已用完",
    "global_quota_exhausted": "全局今日模型额度已用完",
    "quota_unavailable": "暂时无法核实今日用量",
    "qq_auth_invalid_json": "QQ 鉴权响应不是有效 JSON",
    "qq_auth_invalid_object": "QQ 鉴权响应不是 JSON 对象",
    "qq_auth_invalid_token": "QQ 鉴权响应缺少有效的 access_token",
    "qq_auth_invalid_expiry": "QQ 鉴权响应中的令牌有效期格式错误",
    "qq_auth_refused": "QQ 鉴权接口返回业务错误，请检查应用配置",
    "qq_auth_endpoint": "QQ 鉴权服务地址无效",
    "qq_auth_timeout": "QQ 鉴权请求超时",
    "qq_auth_network": "未能连通 QQ 鉴权服务，请检查网络和服务地址",
    "circuit_open": "服务暂时熔断，未请求",
    "secret_missing": "缺少凭据",
    "rate_limited": "对端限流",
    "empty": "未返回正文",
    "missing_finish": "缺少结束信号",
    "output_limit": "达到输出上限",
    "invalid_receipt": "回执格式不兼容",
    "missing_message_id": "平台未返回消息编号",
    "account_mismatch": "登录账号不一致",
    "worker_unavailable": "后台连接检查失败",
    "connection_changed": "检查期间连接已变化",
    "connection_lost": "连接中断",
    "event_queue_full": "待处理事件过多",
    "lease_expired": "执行租约已过期",
    "not_configured": "未配置",
    "delivery_unknown": "平台回执未确认",
    "ticket_sleeping": "休息中，等待查看",
    "ticket_busy": "忙碌中，等待查看",
}
_TOKEN = re.compile(r"[a-z][a-z0-9_.-]{0,63}")
_MODEL = re.compile(r"[\w.:+/@-]{1,96}")
_IDS = re.compile(r"(?:[a-z]{1,12}_)?[a-f0-9]{16,64}")
_METRICS = frozenset(
    [
        "duration_ms",
        "timeout_ms",
        "output_chars",
        "http_status",
        "attempt",
        "revision",
        "parts_total",
        "parts_sent",
        "count",
        "model_requests", "usage_reports", "prompt_tokens", "completion_tokens",
        "gist_candidates", "gist_shortlist", "gist_selected",
        "recent_candidates", "recent_shortlist", "recent_selected",
        "context_chars", "history_chars", "record_chars",
    ]
)
_FLAGS = frozenset(["retryable", "fallback", "called", "executed", "is_group"])
_REF_KEYS = frozenset(
    [
        "operation_id",
        "trace_id",
        "attempt_id",
        "run_id",
        "call_id",
        "request_id",
        "turn_id",
        "entry_id",
        "media_id",
        "connection_id",
    ]
)


def digest_ref(value: str) -> str:
    return hashlib.sha256(("ling.diagnostic\0" + value).encode()).hexdigest()[:32]


@contextmanager
def scope(*, fresh: bool = False, **fields: Any) -> Iterator[dict[str, Any]]:
    previous = {} if fresh else current()
    context = {**previous, **{key: value for key, value in fields.items() if value is not None}}
    if previous.get("owner_only"):
        context["owner_only"] = True
    for name in ("trace_id", "operation_id"):
        if not context.get(name):
            context[name] = new_ref()
    token = diagnostic_scope.set(context)
    try:
        with logging_context(
            fresh=fresh,
            trace_id=context["trace_id"],
            turn_id=context.get("turn_id"),
            diagnostic_owner="1" if context.get("owner_only") else None,
        ):
            yield context
    finally:
        diagnostic_scope.reset(token)


def _safe_fields(fields: dict[str, Any]) -> dict[str, Any]:
    data: dict[str, Any] = {}
    for key, value in fields.items():
        if value is None:
            continue
        if key in _FLAGS and type(value) is bool:
            data[key] = value
        if (
            key in _METRICS
            and type(value) in (int, float)
            and 0 <= value < 2**53
            and math.isfinite(value)
            and (key != "http_status" or type(value) is int and 100 <= value <= 599)
        ):
            data[key] = value
        if not isinstance(value, str):
            continue
        if (
            key == "trace_id"
            and re.fullmatch("[0-9a-fA-F]{8,64}", value)
            or key in _REF_KEYS
            and _IDS.fullmatch(value)
        ):
            data[key] = value
        if key in ("stage", "code", "task", "profile") and _TOKEN.fullmatch(value):
            data[key] = value
        if key == "format_issue" and value in _GROUP_FORMAT:
            data[key] = value
        if (
            key in ("instance_id", "model_id", "provider_id")
            and _MODEL.fullmatch(value)
            and "://" not in value
        ):
            data[key] = value
        if key == "next_retry_at" and len(value) <= 40:
            with suppress(ValueError):
                data[key] = datetime.fromisoformat(value).isoformat()
    return data


def reason_text(code: object, *, platform: bool = False) -> str:
    """只返回已登记的公开原因。错误码本身和上游消息可能含私密内容。"""
    if not isinstance(code, str):
        return ""
    if match := re.fullmatch(r"qq_auth_http_([1-5][0-9]{2})", code):
        return "QQ 鉴权接口" + http_problem(int(match[1]))
    if platform:
        if code == "provider_error":
            return "平台拒绝请求"
        if code == "provider_unavailable":
            return "平台不可达"
    return _REASONS.get(code, "")


def turn_failure_text(code: object, diagnostic_code: object = None) -> str:
    """Only accept registered reasons for chat. A model 401 is unrelated to the user's login."""
    if isinstance(diagnostic_code, str) and diagnostic_code in ACTION_FAILURES:
        return ACTION_FAILURES[diagnostic_code]
    if diagnostic_code in (
        "tool_stream_invalid", "context_window_exceeded", "model_total_timeout", "model_first_response_timeout",
        "global_quota_exhausted", "quota_unavailable",
    ):
        return reason_text(diagnostic_code)
    if code == "unauthorized":
        return "模型服务拒绝认证，请核对供应商凭据"
    if code == "rate_limited":
        return "模型服务限流，请稍后再试"
    if code == "quota_exhausted":
        return "模型调用额度已用完"
    if code == "secret_missing":
        return "模型服务尚未配置凭据"
    return reason_text(code) or "生成未完成，具体原因未确认"


def description(data: dict[str, Any]) -> tuple[str, str]:
    action, outcome = data["action"], data["outcome"]
    code = data.get("code", "")
    label = ACTIONS[action]
    reason = reason_text(code, platform=data["domain"] == "platform")
    if action == "inbound":
        from ling.inbound_diagnostics import REASONS

        reason = REASONS.get(code, reason)
    http = data.get("http_status")
    if outcome in FAILURES and http and http >= 400:
        status = f"对端返回 HTTP {http}" if action != "http" else f"HTTP {http}"
        reason = f"{reason}（{status}）" if reason else status
    elif "timeout" in code and not reason:
        reason = "等待超时"
    message = f"{label} · {reason or OUTCOMES[outcome]}"
    if action == "group_decision" and data.get("format_issue") in _GROUP_FORMAT:
        message += " · " + _GROUP_FORMAT[data["format_issue"]]
    if data.get("called") is False and action in {"candidate", "probe"}:
        message += " · 未发起请求"
    if data.get("output_chars") == 0:
        message += " · 正文 0 字"
    if data.get("executed") is False and action in {"inbound", "mcp", "invoke", "send", "delivery", "manual_send"}:
        message += " · " + ("未进入发送" if action == "inbound" else "未执行")
    advice = ""
    if action == "connection" and outcome == "unknown":
        advice = "核对该实例后续是否建立新连接，断开前未确认的操作需单独查询回执。"
    elif outcome == "unknown":
        advice = "请先核对原操作的回执。结果确认前避免重复执行。"
    elif outcome == "retrying":
        advice = "查看下一次尝试及回执，当前尚未确认恢复。"
    elif action == "graph_rebuild" and outcome in FAILURES:
        advice = "分别核对记忆整理和星图构建结果。已提交的整理无需重复执行。"
    elif outcome in FAILURES:
        if action == "download" and code == "media_channel_unavailable":
            advice = "请检查该会话的来源渠道是否已启用并连接。"
            if data.get("next_retry_at"):
                advice += "已安排稍后重试。"
            elif data.get("retryable") is False:
                advice += "已停止自动重试。"
        elif action == "download" and data.get("next_retry_at"):
            advice = "已安排稍后重试，可按媒体编号核对后续结果。"
        elif action == "download" and data.get("retryable") is False:
            advice = "已停止自动重试。请核对来源、链接有效期及大小限制，必要时重新提供媒体。"
        elif code == "context_window_exceeded":
            advice = "请缩短本次输入或在供应商管理中核对该型号的上下文窗口。"
        elif http in (401, 403) or code in {"secret_missing", "unauthorized"}:
            advice = "核对当前实例使用的凭据和权限。"
        elif http == 429:
            advice = "对端正在限流。请核对配额、并发和重试间隔。"
        elif http and http >= 500 and action != "http":
            advice = "按同一请求核对接入服务的记录。仅凭本次响应无法确认更上游的原因。"
        elif "timeout" in code:
            advice = "核对超时发生的阶段、等待期限和同一目标附近的请求耗时。"
        else:
            advice = {
                "platform": "核对该实例的连接、账号与平台回执。",
                "task": "核对任务认领、租约和最近一次执行结果。",
                "service": "核对实例最近进度及重启记录。",
                "model": "检查同一模型近期请求、备用模型和配置版本。",
                "memory": "核对本次检索或写入结果，确认是否使用了降级路径。",
                "media": "核对媒体来源、取件权限和下载结果。",
                "speech": "核对语音服务和播放或投递回执。",
                "maintenance": "在维护任务中核对执行阶段和最终验证结果。",
            }.get(data["domain"], "查看同次操作中最早失败的步骤和后续结果。")
    return message, advice


def record(
    domain: str,
    action: str,
    outcome: str,
    *,
    stage: str = "",
    code: str = "",
    owner_only: bool = False,
    **fields: Any,
) -> None:
    """Only registered categories and typed metadata cross the archive boundary."""
    if domain not in DOMAINS or action not in ACTIONS or outcome not in OUTCOMES:
        return
    try:
        context = current()
        data = _safe_fields({**context, **fields, "stage": stage, "code": code})
        data.setdefault("trace_id", new_ref())
        data.setdefault("operation_id", data.get("call_id") or data.get("run_id") or new_ref())
        data.update(
            domain=domain,
            action=action,
            outcome=outcome,
            event_id=new_ref(),
            service_instance_id=BOOT_ID,
            owner_only=bool(owner_only or context.get("owner_only")),
        )
        message, data["advice"] = description(data)
        level = (
            logging.ERROR
            if outcome == "failed"
            else logging.WARNING
            if outcome in FAILURES
            else logging.INFO
        )
        extra = {"event_name": "diagnostic", "diagnostic": data, "trace_id": data["trace_id"]}
        # 容器日志只需区分中断原因。不要把整份诊断、原始结束帧或工具参数带出去。
        if (
            domain == "model" and action == "candidate" and code == "tool_stream_invalid"
            and data.get("stage") in (
                "tool_stop", "tool_length", "tool_content_filter", "tool_tool_calls",
                "tool_eof", "tool_other",
            )
            and type(data.get("count")) is int
        ):
            extra["attributes"] = {
                "code": code, "finish_reason": data["stage"].removeprefix("tool_"),
                "tool_fragments": data["count"],
            }
        logger.log(level, message, extra=extra)
    except Exception:
        # Diagnostics must never change the outcome of the observed operation.
        return


def projection(domain: str, action: str, outcome: str, **fields: Any) -> dict[str, Any]:
    """Build the public projection again at the sink, ignoring arbitrary log attributes."""
    if domain not in DOMAINS or action not in ACTIONS or outcome not in OUTCOMES:
        raise ValueError("unregistered diagnostic event")
    data = _safe_fields(fields)
    data.update(domain=domain, action=action, outcome=outcome, service_instance_id=BOOT_ID)
    data["event_id"] = (
        fields.get("event_id")
        if re.fullmatch("[0-9a-f]{32}", str(fields.get("event_id")))
        else new_ref()
    )
    data.setdefault("operation_id", new_ref())
    data["owner_only"] = fields.get("owner_only") is True
    data["message"], data["advice"] = description(data)
    return data


def fingerprint(data: dict[str, Any]) -> str | None:
    if data.get("outcome") not in FAILURES:
        return None
    return digest_ref(
        "|".join(
            str(data.get(key, ""))
            for key in (
                "domain",
                "action",
                "process",
                "route_id",
                "stage",
                "code",
                "http_status",
                "task",
                "provider_id",
                "model_id",
                "instance_id",
                "revision",
                "owner_only",
            )
        )
    )
