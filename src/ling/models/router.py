"""模型路由：按职责 profile 选主/备，统一超时、熔断与错误分类。

约束（设计文档 §8.2）：
- 一次轮次固定一个 config revision。
- 只有**尚未产生外部副作用与已发送文本**时才允许透明回退。
- 流式中途失败必须把失败告诉调用方，并保留已交付部分。
"""

from __future__ import annotations

import asyncio
import contextlib
import logging
import time
from collections.abc import AsyncGenerator, AsyncIterator, Awaitable, Callable, Sequence
from dataclasses import dataclass, replace
from typing import Any, Literal

from ling.models import call_evidence
from ling.models.http_evidence import transport_code
from ling.models.quota import TokenQuotaStore, estimate_tokens_for, quota_denial
from ling.models.registry import ProviderRegistry, UnknownProviderError
from ling.models.request_limits import ContextWindowExceeded, InputTooLarge, limit_request
from ling.models.tool_wire import ToolEndpointRejected, ToolOptionRejected, ToolStreamError
from ling.ops.diagnostics import current_operation, current_trace, new_ref, record, scope
from ling.ports.config import EffectiveConfig, ProfileBinding, ProviderConfig
from ling.ports.model import (
    INCOMPLETE_REASONS,
    OUTPUT_LIMIT_REASONS,
    ChatMessageIn,
    ModelChunk,
    ModelChunkKind,
    ModelError,
    ModelErrorKind,
    ModelNotFoundError,
    ModelProvider,
    ModelRequest,
    ModelTarget,
    ProbeResult,
    ProviderKind,
    ToolDefinition,
    Usage,
    provider_native_tools_support,
)

logger = logging.getLogger("ling.models.router")


class RequestWithdrawn(Exception):
    """The caller cannot authorize another transmission of the current input."""


def _model_probe_error(exc: ModelError) -> tuple[str, bool]:
    """Return safe detail and whether this attempt failed to establish availability."""
    if isinstance(exc, ModelNotFoundError):
        return ModelNotFoundError.safe_detail, False
    if exc.kind is ModelErrorKind.auth or exc.http_status in {401, 403}:
        return "鉴权失败，请检查密钥及模型访问权限", False
    if exc.kind is ModelErrorKind.missing_secret:
        return "供应商密钥未配置或无法读取", False
    if exc.kind is ModelErrorKind.timeout or exc.http_status == 408:
        return "模型探测超时，可稍后手动重试", True
    if exc.http_status == 429:
        return "供应商限流（HTTP 429），可稍后手动重试", True
    if exc.http_status is not None and 500 <= exc.http_status <= 599:
        return f"供应商服务暂时异常（HTTP {exc.http_status}），可稍后手动重试", True
    if exc.kind is ModelErrorKind.unavailable and exc.retriable:
        return "未能连接供应商或连接中断，可稍后手动重试", True
    if exc.retriable:
        return "供应商暂时未能完成请求，可稍后手动重试", True
    return "供应商返回错误，请检查端点和模型 ID", False


def _expired(*, first: bool) -> ModelError:
    return ModelError(
        ModelErrorKind.timeout,
        "等待模型首次有效响应超时" if first else "模型请求超过整体时限",
        diagnostic_code="model_first_response_timeout" if first else "model_total_timeout",
    )


@contextlib.asynccontextmanager
async def _within(total_by: float, first_by: float | None = None) -> AsyncIterator[None]:
    """只包一次等待，不把超时取消传给消费片段的代码。同步解码也要复核截止时刻。"""
    deadline = min(first_by, total_by) if first_by is not None else total_by
    now = time.monotonic()
    if now >= deadline:
        raise _expired(first=now < total_by)
    timer = asyncio.timeout(deadline - now)
    try:
        async with timer:
            yield
    except TimeoutError as exc:
        if not timer.expired():
            raise
        raise _expired(first=deadline < total_by) from exc
    now = time.monotonic()
    if timer.expired() or now >= deadline:
        raise _expired(first=now < total_by)


@dataclass
class HealthRecord:
    consecutive_failures: int = 0
    opened_until: float = 0.0
    last_error: str | None = None
    last_latency_ms: int | None = None

    def is_open(self) -> bool:
        return time.monotonic() < self.opened_until


@dataclass
class StreamOutcome:
    """一次流式调用的结果汇总（供 turn 记录与费用统计）。"""

    text: str = ""
    target: ModelTarget | None = None
    finish_reason: str | None = None
    error: ModelError | None = None
    fallback_used: bool = False
    delivered_any: bool = False
    # 供应商是否在**这次响应里提出过工具调用**（不论参数是否完整）。
    #
    # 为什么必须与 ``delivered_any`` 分开：回退的判据是"有没有产生外部
    # 副作用"，而"提出了一个工具调用"就是副作用的**前一步**。原来只看
    # `delivered_any`，于是"模型提出 clock.now、参数还没收全就断流"这种
    # 情况会被当成"什么都没发生"，透明回退到备用模型重放同一轮——
    # 备用模型会重新提出调用，而编排层已经可能执行过前一轮的工具了。
    tool_call_proposed: bool = False
    usage: Usage | None = None
    ttft_ms: float = 0.0
    latency_ms: float = 0.0
    # Provider iteration includes network/buffering, not downstream lease
    # checks, processing of the current chunk or accounting on stream exhaustion.
    provider_wait_ms: float | None = None
    consumer_ms: float = 0.0
    accounting_ms: float | None = None
    # Server-side provenance only. A rejected request does not constitute recall.
    evidence_received: bool = False

    @property
    def no_output_reason(self) -> Literal["output_limit", "empty", "missing_finish"] | None:
        """Classify an exhausted stream, not the role's decision to stay silent."""
        if self.error is not None or self.text.strip() or self.tool_call_proposed:
            return None
        if self.finish_reason in OUTPUT_LIMIT_REASONS:
            return "output_limit"
        return "empty" if self.finish_reason else "missing_finish"


def _has_tool_payload(chunk: ModelChunk) -> bool:
    # 首个参数分片或调用 ID 出现后就不能重放，哪怕后续没有形成完整调用。
    return (
        chunk.is_tool_event() or chunk.kind == ModelChunkKind.tool_call
        or chunk.provider_call_id is not None
    )


class ModelRouter:
    """把 profile → provider/model 的解析与调用集中在一处。"""

    MODEL_PROBE_MAX_TOKENS = 512
    BREAKER_THRESHOLD = 3
    BREAKER_COOLDOWN_SECONDS = 20.0

    def __init__(
        self,
        registry: ProviderRegistry,
        quota: TokenQuotaStore | None = None,
    ) -> None:
        self._registry = registry
        self._health: dict[str, HealthRecord] = {}
        # 额度记账是可选的：worker 的记忆提炼、单元测试与离线脚本里没有
        # 数据库会话，也不该为了"记个数"去连库。没有 quota 时行为与从前一致
        # （不限额），而不是偷偷按某个默认值拦调用。
        self._quota = quota

    # ---------------------------------------------------------- 解析

    def _resolved_binding(
        self, config: EffectiveConfig, profile: str
    ) -> tuple[ProfileBinding, str]:
        """职责 → 真正要调的那家/那个模型。

        **判定只有一份**：`EffectiveConfig.resolve_profile`（显式 → 所属槽位 →
        不可用，只走一层）。这里不再自己判"有没有绑定"——上了默认槽位之后，
        "有没有绑定"和"有没有可用模型"已经不是一回事了，各判一次的结果是
        路由认为没有模型可调、而设置页显示一切正常。

        返回的 ``ProfileBinding`` 是**解析之后**的样子（provider/model 已经
        换成真正要调的），调用方不用再关心它是显式来的还是槽位来的。
        """
        resolved = config.resolve_profile(profile)
        if not resolved.usable or not resolved.provider_id or not resolved.model_id:
            raise ModelError(
                ModelErrorKind.unsupported,
                f"职责 {profile} 没有可用模型：{resolved.reason}。请在设置里配置后再试",
                retriable=False,
            )
        stored = config.routing_binding(profile)
        binding = ProfileBinding(
            profile=profile,
            provider_id=resolved.provider_id,
            model_id=resolved.model_id,
            # 跟随其他职责时沿用它的显式备用模型，实际调用仍归原职责。
            fallback_provider_id=stored.fallback_provider_id if stored else None,
            fallback_model_id=stored.fallback_model_id if stored else None,
        )
        return binding, resolved.reason

    def native_tools_support(self, config: EffectiveConfig, profile: str) -> bool:
        """Can the selected Ling adapter encode this protocol? Not an assertion about the server."""
        try:
            binding, _reason = self._resolved_binding(config, profile)
        except ModelError:
            return False
        pcfg = config.providers.get(binding.provider_id)
        if pcfg is None:
            return False
        try:
            provider = self._provider(config, binding)
        except (UnknownProviderError, ModelError):
            return False
        return provider_native_tools_support(provider)

    def fallback_encodes_tools(self, config: EffectiveConfig, profile: str) -> bool:
        try:
            binding,_ = self._resolved_binding(config,profile)
            fallback=self._binding_for(config,binding,fallback=True)
            if not fallback:
                return False
            pcfg=config.providers.get(fallback.provider_id)
            return bool(pcfg and pcfg.enabled and (config.test_mode or pcfg.kind!=ProviderKind.fake.value)
                        and provider_native_tools_support(self._provider(config,fallback)))
        except (UnknownProviderError,ModelError):
            return False

    def resolve(self, config: EffectiveConfig, profile: str) -> tuple[ModelTarget, ProfileBinding]:
        binding, _reason = self._resolved_binding(config, profile)
        target = ModelTarget(
            provider_id=binding.provider_id,
            model_id=binding.model_id,
            profile=profile,
            config_revision=config.revision,
        )
        return target, binding

    def _binding_for(self, config: EffectiveConfig, binding: ProfileBinding, *, fallback: bool):
        if not fallback:
            return binding
        if not binding.fallback_provider_id or not binding.fallback_model_id:
            return None
        if not config.can_fallback(binding):
            return None
        # 这里只选择目标，消息和输出预算在发送时按实际候选重新计算。
        return ProfileBinding(
            profile=binding.profile,
            provider_id=binding.fallback_provider_id,
            model_id=binding.fallback_model_id,
        )

    def _provider(self, config: EffectiveConfig, binding: ProfileBinding) -> ModelProvider:
        try:
            provider = self._registry.provider_for(config, binding)
        except UnknownProviderError as exc:
            raise ModelError(ModelErrorKind.unavailable, str(exc), retriable=False) from exc
        # 硬门：非测试模式下绝不允许用 fake provider 冒充模型。
        # 否则用户会把确定性假回复当成角色真实发言（设计文档 §8.2 披露等级一致）。
        if not config.test_mode and getattr(provider, "kind", None) is ProviderKind.fake:
            raise ModelError(
                ModelErrorKind.unsupported,
                f"{binding.provider_id} 是测试用 fake provider，非测试模式下不能使用；"
                "请在设置里绑定真实供应商",
                retriable=False,
            )
        return provider

    # ---------------------------------------------------------- 额度

    @property
    def quota(self) -> TokenQuotaStore | None:
        """这份 token 账本（没装配时为 ``None``）。

        为什么开放一个**只读**属性：看视频要查"今天这家还有额度吗"，而那份账
        就挂在这里（`_quota_block` 每次调用前查的就是它）。让调用方去摸
        `_quota` 私有字段，等于把"账本放在哪"变成实现细节——换个存法就会有
        一处悄悄失效。这里只暴露对象本身，**不给** reset/clear 之类的方法：
        账本只能被 `record()` 写。
        """
        return self._quota

    async def _quota_block(self, pcfg: ProviderConfig | None) -> ModelError | None:
        if pcfg is None:
            return None
        denial = await quota_denial(self._quota, pcfg)
        if denial is None:
            return None
        logger.warning("供应商 %s 暂停调用，%s", pcfg.provider_id, denial.reason)
        if denial.used is None:
            return ModelError(ModelErrorKind.unavailable, denial.reason, diagnostic_code="quota_unavailable")
        return ModelError(
            ModelErrorKind.quota_exhausted, denial.reason, retriable=False,
            diagnostic_code="global_quota_exhausted" if denial.shared else "quota_exhausted",
        )

    async def _record_usage(
        self,
        target: ModelTarget,
        provider: ModelProvider,
        messages: list[ChatMessageIn],
        outcome: StreamOutcome,
        tool_tokens: int,
        step: dict[str, Any],
    ) -> None:
        """把这次调用的 token 记进当日额度。

        优先用供应商回执（``provider.last_usage``）；没有回执时按文本估算，
        并标记 ``estimated``——否则不支持 usage 的兼容端点会永远显示 0，
        额度就成了摆设。记账失败**不能**影响这一轮回复：额度是记账，
        回复才是用户要的东西。
        """
        try:
            usage = getattr(provider, "last_usage", None)
            tokens = 0
            if usage is not None:
                tokens = usage.total_tokens or (usage.prompt_tokens + usage.completion_tokens)
            estimated = tokens <= 0
            if estimated:
                tokens = estimate_tokens_for(messages, outcome.text) + tool_tokens
            # 与当日用量共用一个结果。调用中断时保留未知，不能填成零。
            step.update(tokens=tokens, estimated=estimated)
            if self._quota is None:
                return
            await self._quota.record(
                target.provider_id,
                tokens,
                estimated=estimated,
                profile=target.profile,
                prompt_tokens=usage.prompt_tokens if usage else 0,
                cached_tokens=usage.cached_tokens if usage else None,
            )
        except Exception as exc:  # noqa: BLE001 - 记账失败不影响回复
            logger.warning("token 用量记账失败（%s）：%s", target.provider_id, type(exc).__name__)

    # ---------------------------------------------------------- 调用

    async def stream(
        self,
        config: EffectiveConfig,
        *,
        profile: str,
        messages: list[ChatMessageIn],
        trace_id: str | None = None,
        allow_fallback: bool = True,
        before_fallback: Callable[[], Awaitable[None]] | None = None,
        recheck_authorization: Callable[[], Awaitable[None]] | None = None,
        tools: Sequence[ToolDefinition] = (),
        tool_choice: str | None = None,
        parallel_tool_calls: bool | None = None,
        pinned_target: ModelTarget | None = None,
    ) -> AsyncIterator[tuple[ModelChunk, StreamOutcome]]:
        """产出 ``(chunk, outcome)``；outcome 在最后一帧包含完整文本与目标。

        回退只发生在**尚未产出任何文本、也未提出工具调用**时。

        ## 工具参数是"整轮固定"的

        ``tools`` / ``tool_choice`` 由调用方（编排层）决定，路由器只**转发**，
        不自己从注册表推断"这一轮能调用什么"。理由是能力闸属于编排层：
        它同时要知道本轮的 profile、kind、以及"这次是不是收尾步骤"。
        路由器若自己填一遍，两处判据迟早走散——而走散的表现是"路由器以为
        能用、编排层以为不能用"，或者反过来。
        """
        policy = (
            "pinned" if pinned_target is not None else
            "tool_continuation" if any(m.is_tool_result() or m.tool_calls for m in messages) else
            "restricted" if not allow_fallback else None
        )
        evidence = call_evidence.begin_call(config, profile, policy=policy)
        call_id = evidence["call_id"] = new_ref()
        common: dict[str, Any] = {
            "call_id": call_id, "profile": profile, "revision": config.revision,
            "operation_id": current_operation() or call_id, "trace_id": current_trace() or new_ref(),
        }
        try:
            binding, _reason = self._resolved_binding(config, profile)
        except ModelError as exc:
            record("model", "candidate", "skipped", stage="resolve", code=exc.kind.value,
                   called=False, **common)
            raise

        candidates = [binding]
        if pinned_target is not None:
            fallback = self._binding_for(config,binding,fallback=True)
            matches = [b for b in (binding,fallback) if b and b.provider_id==pinned_target.provider_id and b.model_id==pinned_target.model_id]
            if not matches or pinned_target.config_revision!=config.revision or pinned_target.profile!=profile:
                record("model", "candidate", "denied", stage="resolve", code="target_changed",
                       called=False, **common)
                raise ModelError(ModelErrorKind.unsupported,"模型回执不属于原调用目标")
            candidates=matches[:1]
        elif policy is None:
            fb = self._binding_for(config, binding, fallback=True)
            if fb is not None:
                candidates.append(fb)
            else:
                evidence["policy"] = "unavailable" if binding.fallback_provider_id else "not_configured"

        # 一次调用只有一份总时间。切换备用和协议兼容重试都不能重置它。
        initial = config.providers.get(candidates[0].provider_id) or config.request_policy
        overall_by = time.monotonic() + initial.timeout_seconds
        last_error: ModelError | None = None
        for index, candidate in enumerate(candidates):
            if time.monotonic() >= overall_by:
                raise _expired(first=False)
            target = ModelTarget(
                provider_id=candidate.provider_id,
                model_id=candidate.model_id,
                profile=profile,
                config_revision=config.revision,
                fallback_used=index > 0 or bool(pinned_target and pinned_target.fallback_used),
            )
            step = call_evidence.candidate(evidence, target)
            fields: dict[str, Any] = {
                **common, "provider_id": target.provider_id, "model_id": target.model_id,
                "attempt": index + 1, "fallback": target.fallback_used,
            }
            health_key = f"{candidate.provider_id}/{candidate.model_id}"
            health = self._health.setdefault(health_key, HealthRecord())
            if health.is_open():
                evidence["result"] = step["result"] = "circuit_open"
                record("model", "candidate", "skipped", stage="circuit", code="circuit_open",
                       called=False, **fields)
                last_error = ModelError(
                    ModelErrorKind.unavailable,
                    f"{target.label} 连续失败，已暂时熔断",
                    retriable=True,
                )
                continue

            try:
                provider=self._provider(config,candidate)
            except ModelError as exc:
                evidence["result"] = step["result"] = exc.kind.value
                record("model", "candidate", "skipped", stage="resolve", code=exc.kind.value,
                       called=False, **fields)
                last_error=exc
                continue
            pcfg = config.providers.get(candidate.provider_id)
            async with _within(overall_by):
                quota_block = await self._quota_block(pcfg)
            if quota_block is not None:
                # 这一家今天的额度用完了：不调用，直接当作这一候选不可用。
                # 有回退就换下一家，没有就把原因交给上层——静默失败会让
                # 用户以为"她今天不想说话"。
                evidence["result"] = step["result"] = quota_block.kind.value
                code = quota_block.diagnostic_code or quota_block.kind.value
                record("model", "candidate", "denied", stage="quota", code=code, called=False, **fields)
                # 全局日额无法核实时所有候选都要停。单家限额不影响独立的备用模型。
                if code == "global_quota_exhausted" or (
                    code == "quota_unavailable" and config.request_policy.daily_limit_effective() is not None
                ):
                    raise quota_block
                last_error = quota_block
                continue
            if tools and not provider_native_tools_support(provider):
                # Never let a plain-text fallback masquerade as a tool-capable generation.
                evidence["result"] = step["result"] = "unsupported_capability"
                record("model", "candidate", "skipped", stage="resolve", code="unsupported_capability",
                       called=False, **fields)
                last_error = ModelError(ModelErrorKind.unsupported, "该候选适配器没有工具协议编码", retriable=False)
                continue
            # The caller authorized the initial input. Check again after a quota
            # lookup or on a different candidate, without rotating the first menu.
            refresh = before_fallback if index > 0 else None
            waited = self._quota is not None and pcfg is not None and (
                pcfg.daily_limit_effective() is not None or pcfg.global_policy.daily_limit_effective() is not None
            )
            recheck = recheck_authorization if index > 0 or waited else None
            if refresh or recheck:
                evidence["result"] = step["result"] = "recheck"
                try:
                    async with _within(overall_by):
                        if refresh:
                            await refresh()
                        if recheck:
                            await recheck()
                except Exception:
                    record("model", "candidate", "denied", stage="recheck", code="recheck",
                           called=False, **fields)
                    raise
            request = ModelRequest(
                model_id=candidate.model_id,
                messages=messages,
                # 温度不再由我们决定：不传 = 不发这个字段，用上游默认值。
                temperature=None,
                profile=profile,
                config_revision=config.revision,
                trace_id=trace_id,
                timeout_seconds=(pcfg or config.request_policy).timeout_seconds,
                first_response_seconds=(pcfg or config.request_policy).first_response_seconds,
                tools=tuple(tools),
                tool_choice=tool_choice,
                parallel_tool_calls=parallel_tool_calls,
            )
            if pcfg is not None:
                try:
                    # Start from the authorized input for *this* attempt, after
                    # before_fallback has had a chance to refresh the action menu.
                    request = limit_request(request, pcfg, evidence=step)
                except ContextWindowExceeded as exc:
                    # Local budget failure. No upstream call, quota or breaker penalty.
                    evidence["result"] = step["result"] = "context_window_exceeded"
                    record("model", "candidate", "failed", stage="context", code="context_window_exceeded",
                           called=False, **fields)
                    last_error = exc
                    continue
            # Budgeting can repack or remove a whole block. Use compiler provenance
            # and this candidate's cuts, never a substring search over user text.
            has_evidence = any(
                section.lane == "evidence"
                for message in messages if message.role == "system" and message.system_layout
                for section in message.system_layout.sections
            ) and "evidence" not in step.get("dropped_lanes", ())
            step["evidence_included"] = has_evidence
            outcome = StreamOutcome(target=target, fallback_used=index > 0)
            tool_tokens = 0
            started = time.monotonic()
            if started >= overall_by:
                raise _expired(first=False)
            total_by = min(overall_by, started + request.timeout_seconds)
            first_by: float | None = started + request.first_response_seconds
            step.update(
                remaining_ms=round((total_by - started) * 1000),
                first_response_limit_ms=round(request.first_response_seconds * 1000),
                total_limit_ms=round(request.timeout_seconds * 1000),
            )
            stream = self._compatible_stream(provider, request, recheck_authorization)
            completed = False
            try:
                step["called"] = True
                evidence["result"] = step["result"] = "interrupted"
                record("model", "candidate", "retrying" if index else "started",
                       stage="fallback" if index else "provider", **fields)
                waiting_since = started
                # A consumer can run tools between chunks. Keep the model scope inside
                # each provider read so it never leaks into the caller or a peer task.
                prefix: list[str] = []
                ended = False
                while True:
                    try:
                        with scope(**fields):
                            async with _within(total_by, first_by):
                                chunk = await anext(stream, None)
                    except ModelError as error:
                        if ended and error.diagnostic_code == "model_total_timeout":
                            # 已完成后只在剩余时间内收取 usage，不让尾帧或消费方耗时推翻有效结束。
                            break
                        raise
                    if chunk is None:
                        break
                    received = time.monotonic()
                    outcome.provider_wait_ms = (outcome.provider_wait_ms or 0.0) + (received - waiting_since) * 1000
                    waiting_since = received
                    if first_by is not None and (chunk.progress or chunk.delta.strip() or _has_tool_payload(chunk)):
                        first_by = None
                        step["first_response_ms"] = round(outcome.provider_wait_ms)
                    if chunk.progress == "tool":
                        outcome.tool_call_proposed = True
                    if chunk.progress and not (chunk.delta or chunk.done or _has_tool_payload(chunk)):
                        continue
                    if not outcome.delivered_any and not outcome.tool_call_proposed and not _has_tool_payload(chunk):
                        if not chunk.delta.strip() and not chunk.done:
                            # 空帧和前导空白不构成有效响应，切换供应商时也不串入下一份回答。
                            if chunk.delta:
                                prefix.append(chunk.delta)
                            continue
                        if prefix:
                            chunk = replace(chunk, delta="".join(prefix) + chunk.delta)
                            prefix.clear()
                    if chunk.delta:
                        if not outcome.delivered_any:
                            outcome.ttft_ms = outcome.provider_wait_ms
                        outcome.text += chunk.delta
                        outcome.delivered_any = True
                    if _has_tool_payload(chunk):
                        outcome.tool_call_proposed = True
                    if self._quota and chunk.tool_call_complete and chunk.tool_call:
                        # 只对组装完成的工具调用估一次，不重复计算分片，也不保存参数。
                        call = chunk.tool_call
                        tool_tokens += estimate_tokens_for((), call.name + call.arguments)
                    if chunk.delta or chunk.done or outcome.tool_call_proposed:
                        step["response_received"] = True
                        outcome.evidence_received = has_evidence
                    if chunk.done:
                        ended, first_by = True, None
                        outcome.finish_reason = chunk.finish_reason
                        # Do not copy arbitrary provider strings into the diagnostics.
                        if chunk.finish_reason in INCOMPLETE_REASONS | {
                            "stop", "end_turn", "stop_sequence", "tool_calls", "tool_use", "function_call",
                        }:
                            step["finish_reason"] = chunk.finish_reason
                        evidence["result"] = step["result"] = outcome.no_output_reason or "returned"
                    try:
                        yield chunk, outcome
                    finally:
                        waiting_since = time.monotonic()
                        outcome.consumer_ms += (waiting_since - received) * 1000
                outcome.provider_wait_ms = (outcome.provider_wait_ms or 0.0) + (time.monotonic() - waiting_since) * 1000
                no_output = outcome.no_output_reason
                evidence["result"] = step["result"] = no_output or "returned"
                if no_output is not None:
                    # Only the code and configured limit: do not log prompts,
                    # private reasoning, provider body, or emitted content.
                    logger.warning(
                        "模型流无可见输出 provider=%s model=%s profile=%s code=%s max_output=%s",
                        target.provider_id,
                        target.model_id,
                        profile,
                        no_output,
                        request.max_tokens,
                    )
                health.consecutive_failures = 0
                health.last_latency_ms = int(outcome.provider_wait_ms)
                health.last_error = None
                completed = True
                return
            except RequestWithdrawn:
                evidence["result"] = step["result"] = "recheck"
                record("model", "request", "denied", stage="recheck", code="recheck", called=False, **fields)
                raise
            except asyncio.CancelledError:
                # 用户主动停止：不算 provider 故障
                raise
            except ModelError as exc:
                # A model rejecting media is not an outage: ordinary text may still work.
                media_rejection = request.has_media and (
                    exc.kind is ModelErrorKind.unsupported
                    or (exc.kind is ModelErrorKind.error and exc.http_status in {400, 413, 415, 422})
                )
                counts_as_outage = (
                    not media_rejection and exc.http_status != 413
                    and not isinstance(exc, (InputTooLarge, ToolEndpointRejected, ToolStreamError))
                )
                if counts_as_outage:
                    health.consecutive_failures += 1
                health.last_error = exc.kind.value
                if counts_as_outage and health.consecutive_failures >= self.BREAKER_THRESHOLD:
                    health.opened_until = time.monotonic() + self.BREAKER_COOLDOWN_SECONDS
                    logger.warning(
                        "%s 连续失败 %d 次，熔断 %s 秒：这期间不再尝试它",
                        health_key,
                        health.consecutive_failures,
                        int(self.BREAKER_COOLDOWN_SECONDS),
                    )
                # **供应商失败必须留一行日志。**
                #
                # 原来这里只更新进程内的 health 记录：一次 401 / 模型名不存在
                # / 供应商 5xx 之后，日志里**一个字都没有**——运维看到的只有
                # 上游那句「轮次结束但没有可交付文本」。而 health 是内存态，
                # 重启即失，事后完全无法回溯。
                #
                # 只记 code 与供应商/模型，不记 messages 正文（那里面有用户的
                # 聊天内容）。``_breaker`` 打开的那一刻也顺带说明，否则
                # "为什么接下来 20 秒都直接失败"又是一条无从解释的现象。
                logger.warning(
                    "模型调用失败 provider=%s model=%s profile=%s code=%s retriable=%s http=%s",
                    target.provider_id,
                    target.model_id,
                    profile,
                    exc.kind.value,
                    exc.retriable,
                    exc.http_status,
                )
                outcome.error = exc
                if exc.deadline_phase:
                    step["timeout_phase"] = exc.deadline_phase
                evidence["result"] = step["result"] = "tool_stream_invalid" if isinstance(exc, ToolStreamError) else exc.kind.value
                last_error = exc
                if (
                    isinstance(exc, ToolStreamError) or outcome.delivered_any or outcome.tool_call_proposed
                    or time.monotonic() >= overall_by
                ):
                    # 已经交付过文本、或已经提出过工具调用：不换模型重放。
                    #
                    # 第二种是新加的（原来只看 `delivered_any`）。"提出了调用"
                    # 意味着这一轮**可能已经执行过** —— 编排层是边收参数边
                    # 决定要不要执行的，路由器没有那个视野。此时换一家重放，
                    # 等于让两个供应商各提一批调用，而用户只会看到其中一批的
                    # 结果。宁可失败，也不重放。
                    raise
                continue
            except Exception as exc:  # noqa: BLE001 - provider 边界统一归类
                wrapped = ModelError(ModelErrorKind.error, f"provider 异常: {type(exc).__name__}", retriable=True)
                health.consecutive_failures += 1
                health.last_error = wrapped.message
                if health.consecutive_failures >= self.BREAKER_THRESHOLD:
                    health.opened_until = time.monotonic() + self.BREAKER_COOLDOWN_SECONDS
                    logger.warning(
                        "%s 连续失败 %d 次，熔断 %s 秒：这期间不再尝试它",
                        health_key,
                        health.consecutive_failures,
                        int(self.BREAKER_COOLDOWN_SECONDS),
                    )
                logger.warning(
                    "模型调用抛了非 ModelError 的异常 provider=%s model=%s profile=%s：%s",
                    target.provider_id,
                    target.model_id,
                    profile,
                    type(exc).__name__,
                )
                evidence["result"] = step["result"] = wrapped.kind.value
                last_error = wrapped
                outcome.error = wrapped
                if outcome.delivered_any or outcome.tool_call_proposed:
                    # 同上面那处 ModelError 分支：提出过调用就不再回退。
                    raise wrapped from exc
                continue
            finally:
                with contextlib.suppress(Exception):
                    await stream.aclose()
                # 部分协议在终止帧之后才送 usage。消费结束后更新同一个结果对象。
                if outcome.error and (outcome.delivered_any or outcome.tool_call_proposed):
                    evidence["policy"] = "tool_proposed" if outcome.tool_call_proposed else "partial_output"
                with contextlib.suppress(Exception):
                    outcome.usage = getattr(provider, "last_usage", None)
                if completed or outcome.text or tool_tokens or outcome.usage is not None:
                    # 每个候选只有一次记账尝试。中断时只记已收到的回执或部分输出。
                    accounting_started = time.monotonic()
                    await self._record_usage(target, provider, request.messages, outcome, tool_tokens, step)
                    outcome.accounting_ms = (time.monotonic() - accounting_started) * 1000
                outcome.latency_ms = (time.monotonic() - started) * 1000
                self._record_candidate(fields, step, outcome, fallback=index > 0)

        raise last_error or ModelError(
            ModelErrorKind.unavailable, "没有可用的模型候选", retriable=True
        )

    @staticmethod
    def _record_candidate(
        fields: dict[str, Any], step: dict[str, Any], outcome: StreamOutcome, *, fallback: bool,
    ) -> None:
        # The stream is not a delivery receipt. Chars count observed deltas, never reasoning.
        result = step["result"]
        status = "failed"
        code = result
        stage = "stream"
        metrics: dict[str, Any] = dict(duration_ms=int(outcome.latency_ms), output_chars=len(outcome.text))
        if error := outcome.error:
            metrics["retryable"] = error.retriable
            if isinstance(error, ToolStreamError):
                stage = "tool_" + error.finish_reason
                metrics["count"] = error.fragments
            elif error.http_status is not None:
                metrics["http_status"] = error.http_status
                stage = "http"
            elif "timeout_phase" in step:
                stage, code = step["timeout_phase"], error.diagnostic_code
            elif error.kind == ModelErrorKind.timeout and error.__cause__ is not None:
                code = transport_code(error.__cause__)
            if outcome.delivered_any or outcome.tool_call_proposed:
                status = "partial"
        elif result == "returned":
            status = "recovered" if fallback else "succeeded"
            code = "fallback" if fallback else ""
        elif result == "interrupted":
            status = "cancelled"
        step.update(metrics)
        record("model", "candidate", status, stage=stage, code=code, called=True, **fields, **metrics)

    async def _compatible_stream(
        self, provider: ModelProvider, request: ModelRequest,
        recheck_authorization: Callable[[], Awaitable[None]] | None = None,
    ) -> AsyncGenerator[ModelChunk]:
        """One narrowly attributed optional-field retry, same endpoint/authorized tool contract."""
        exposed = False
        try:
            async with contextlib.aclosing(self._timed_stream(provider, request)) as stream:
                async for chunk in stream:
                    exposed |= bool(chunk.delta.strip() or _has_tool_payload(chunk) or chunk.done or chunk.progress == "tool")
                    yield chunk
        except ToolOptionRejected as exc:
            if exposed or any(m.tool_calls or m.is_tool_result() for m in request.messages):
                raise
            if exc.parameter == "tool_choice" and request.tool_choice == "auto":
                retry = replace(request,tool_choice=None)
            elif exc.parameter == "parallel_tool_calls" and request.parallel_tool_calls is not None:
                retry = replace(request,parallel_tool_calls=None)
            else:
                raise
            if recheck_authorization:
                try:
                    await recheck_authorization()
                except Exception as error:
                    # A failed local check must never trigger a provider fallback.
                    raise RequestWithdrawn from error
            record("model", "request", "retrying", stage="compatibility", code="option_rejected",
                   http_status=exc.http_status)
            async with contextlib.aclosing(self._timed_stream(provider, retry)) as stream:
                async for chunk in stream:
                    yield chunk

    @staticmethod
    async def _timed_stream(
        provider: ModelProvider, request: ModelRequest
    ) -> AsyncGenerator[ModelChunk]:
        """把 provider 的异常归一化成 ModelError，并保留取消语义。"""
        agen = provider.stream(request)
        try:
            async for chunk in agen:
                yield chunk
        except asyncio.CancelledError:
            raise
        except ModelError:
            raise
        except TimeoutError as exc:
            raise ModelError(ModelErrorKind.timeout, "模型响应超时", retriable=True) from exc
        except Exception as exc:  # noqa: BLE001
            raise ModelError(ModelErrorKind.error, f"provider 调用失败: {type(exc).__name__}", retriable=True) from exc
        finally:
            aclose = getattr(agen, "aclose", None)
            if aclose is not None:
                await aclose()

    # ---------------------------------------------------------- 诊断

    async def probe(self, config: EffectiveConfig, provider_id: str) -> ProbeResult:
        cfg = config.providers.get(provider_id)
        if cfg is None:
            return ProbeResult(ok=False, detail=f"provider 未登记: {provider_id}")
        try:
            provider = self._registry.get(cfg)
        except UnknownProviderError as exc:
            return ProbeResult(ok=False, detail=str(exc))
        try:
            return await asyncio.wait_for(provider.probe(), timeout=15.0)
        except TimeoutError:
            return ProbeResult(ok=False, detail="连接检查超时", inconclusive=True)
        except Exception as exc:  # noqa: BLE001
            return ProbeResult(ok=False, detail=f"连接检查失败: {type(exc).__name__}")

    async def probe_model(
        self, config: EffectiveConfig, provider_id: str, model_id: str
    ) -> ProbeResult:
        """Verify visible text with one bounded request; do not retry or fall back."""
        with scope(call_id=new_ref(), provider_id=provider_id, model_id=model_id, revision=config.revision):
            try:
                result = await self._probe_model(config, provider_id, model_id)
            except ContextWindowExceeded as exc:
                record("model", "probe", "failed", stage="context", code="context_window_exceeded",
                       called=False)
                return ProbeResult(ok=False, detail=exc.message, inconclusive=True)
            record("model", "probe", "succeeded" if result.ok else "failed",
                   stage="generation", duration_ms=result.latency_ms)
            return result

    async def _probe_model(
        self, config: EffectiveConfig, provider_id: str, model_id: str
    ) -> ProbeResult:
        cfg = config.providers.get(provider_id)
        if cfg is None:
            return ProbeResult(ok=False, detail=f"provider 未登记: {provider_id}")
        try:
            provider = self._registry.get(cfg)
        except UnknownProviderError as exc:
            return ProbeResult(ok=False, detail=str(exc))

        if blocked := await self._quota_block(cfg):
            return ProbeResult(ok=False, detail=blocked.message, inconclusive=True)
        request = ModelRequest(
            model_id=model_id,
            messages=[ChatMessageIn(role="user", content="Reply with OK.")],
            max_tokens=self.MODEL_PROBE_MAX_TOKENS,
            profile="dialogue.fast",
            config_revision=config.revision,
            timeout_seconds=cfg.timeout_seconds, first_response_seconds=cfg.first_response_seconds,
        )
        request = limit_request(request, cfg)
        stream = provider.stream(request)
        started = time.monotonic()
        first_by: float | None = started + request.first_response_seconds
        total_by = started + request.timeout_seconds
        result = StreamOutcome()
        try:
            while True:
                async with _within(total_by, first_by):
                    chunk = await anext(stream, None)
                if chunk is None:
                    break
                if chunk.progress or _has_tool_payload(chunk):
                    first_by = None
                if chunk.delta.strip():
                    result.text = chunk.delta
                    return ProbeResult(
                        ok=True,
                        detail="模型已返回文本",
                        latency_ms=int((time.monotonic() - started) * 1000),
                    )
                if chunk.done:
                    outcome = StreamOutcome(finish_reason=chunk.finish_reason)
                    detail = (
                        "本次探测达到输出上限，未收到可见文本"
                        if outcome.no_output_reason == "output_limit"
                        else "模型请求完成，但没有返回文本"
                    )
                    return ProbeResult(
                        ok=False,
                        detail=detail,
                        inconclusive=True,
                        latency_ms=int((time.monotonic() - started) * 1000),
                    )
            return ProbeResult(
                ok=False,
                detail="连接已结束，未收到可见文本或结束标记",
                inconclusive=True,
                latency_ms=int((time.monotonic() - started) * 1000),
            )
        except ModelError as exc:
            detail, inconclusive = _model_probe_error(exc)
            return ProbeResult(
                ok=False,
                detail=detail,
                inconclusive=inconclusive,
                latency_ms=int((time.monotonic() - started) * 1000),
            )
        except Exception:  # noqa: BLE001
            logger.warning("model probe failed provider=%s model=%s", provider_id, model_id)
            return ProbeResult(
                ok=False,
                detail="模型调用失败，请检查端点、模型 ID 和服务端日志",
                latency_ms=int((time.monotonic() - started) * 1000),
            )
        finally:
            aclose = getattr(stream, "aclose", None)
            if aclose is not None:
                await aclose()
            if result.text or getattr(provider, "last_usage", None):
                await self._record_usage(
                    ModelTarget(provider_id, model_id, "model.probe", config.revision),
                    provider, request.messages, result, 0, {},
                )

    def health_snapshot(self) -> dict[str, dict[str, object]]:
        return {
            key: {
                "consecutive_failures": rec.consecutive_failures,
                "open": rec.is_open(),
                "last_error": rec.last_error,
                "last_latency_ms": rec.last_latency_ms,
            }
            for key, rec in self._health.items()
        }

    def reset_health(self) -> None:
        self._health.clear()


__all__ = ["HealthRecord", "ModelRouter", "StreamOutcome"]
