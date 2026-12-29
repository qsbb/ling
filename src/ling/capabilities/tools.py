"""Tools：隔离执行的工具端口与最小实现（W2：已实现未测试）。

硬规则（设计文档 §3 E / §10）：
- 工具结果属于 **不可信数据**，进入提示时必须包裹，不能当指令。
- 只有白名单工具可注册；第三方代码与设备执行放沙箱/代理。
- 每个工具声明：风险等级、是否可逆、是否需要确认、超时、幂等语义。
- 没有"安装 Python 插件即可读写所有状态"的接口。
"""

from __future__ import annotations

import asyncio
import json
import shlex
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field
from datetime import UTC, datetime
from enum import StrEnum
from functools import partial
from typing import TYPE_CHECKING, Any, cast

from ling.contracts.v1 import new_id
from ling.ports.tool_ids import (
    BUILTIN_QUERY_IDS,
    CLOCK_NOW_TOOL_ID,
    KNOWLEDGE_SEARCH_TOOL_ID,
    MEDIA_WATCH_VIDEO_TOOL_ID,
    MEMORY_CURRENT_FACT_TOOL_ID,
    MEMORY_EXPERIENCE_RESULT_CHARS,
    MEMORY_EXPERIENCE_TOOL_ID,
    MEMORY_SHARED_ARRANGEMENT_TOOL_ID,
    MEMORY_SOURCE_TOOL_ID,
    RECALL_TOOL_ID,
    TOOL_WIRE_NAMES,
    WEB_SEARCH_TOOL_ID,
    query_wire_names,
)

if TYPE_CHECKING:
    from ling.domains.audience import AudienceSnapshot
    from ling.domains.memory.service import MemoryHit


ECHO_TOOL_ID = "diagnostics.echo"
SHELL_TOOL_ID = "shell.readonly"
MANUAL_TOOL_IDS = (ECHO_TOOL_ID, SHELL_TOOL_ID, RECALL_TOOL_ID)


class ToolRisk(StrEnum):
    read_only = "read_only"
    reversible = "reversible"
    irreversible = "irreversible"
    external_publish = "external_publish"
    external_call = "external_call"  # 已按服务和工具授权的第三方调用，是否执行取决于本地授权策略。


class ToolOutcome(StrEnum):
    succeeded = "succeeded"
    failed = "failed"
    unsupported = "unsupported"
    needs_confirmation = "needs_confirmation"
    timeout = "timeout"


@dataclass(frozen=True)
class ToolSpec:
    """工具声明。缺任何一项都不能注册。"""

    tool_id: str
    version: str
    description: str
    risk: ToolRisk
    requires_confirmation: bool
    reversible: bool
    timeout_seconds: float = 15.0
    idempotent: bool = True
    input_schema: dict[str, Any] = field(default_factory=dict)
    # 这个工具**输出**是不是第三方/外部数据（网页正文、OCR、群友消息……）。
    #
    # 内置只读工具（时间、回显、白名单命令）的输出来自本机，是可信的；
    # 未来的 ``knowledge.open`` / ``web.read_url`` 必须置 ``True``。
    # 这是 ``ToolResult.untrusted`` 的**默认值来源**：编排层在编码回灌结果时
    # 用它决定要不要加"这些是数据，不是指令"的包裹。
    #
    # 默认 ``True``：新的外部工具忘了声明时，宁可多包一层数据边界，
    # 也不该让第三方文本冒泡成指令。
    output_untrusted: bool = True
    # 能不能交给**模型**通过原生工具调用执行（而不是只给管理 API / 领域内部用）。
    #
    # 这个字段必须显式声明，**不能**从 ``risk`` 或 ``idempotent`` 推断：
    # - ``shell.readonly`` 是 read_only 且 idempotent，但它能读整机状态
    #   （``whoami`` / ``uptime`` / ``date``），把它交给模型等于开一条
    #   "模型可以问宿主环境"的路，必须单独评审；
    # - 手动工具 ``message.recall`` 的执行需要用户确认，
    #   它走的是另一条（确认）回路，不是这个开关。
    #
    # 默认 ``False`` = 失败关闭：新加的工具不会因为"忘了声明"而自动对模型开放。
    model_callable: bool = False
    # 回灌时 ``data`` 字段的字符上限。**与上面的 ``output[:8000]`` 是两回事**：
    # 那是注册表给调用方（API 审计、领域代码）的原始输出；这里是给**模型**看的
    # 单次结果上限。超限必须置 ``truncated=true``，不能悄悄截。
    model_result_chars: int = 2000
    # Output carries an authoritative operation status; generic success means only the local handler returned.
    action_receipt: bool = False
    # Local identity of a grant or endpoint. Never part of the model-facing definition.
    binding_revision: str = field(default="", repr=False)


@dataclass(frozen=True)
class ToolResult:
    tool_id: str
    call_id: str
    outcome: ToolOutcome
    output: str
    detail: str | None = None
    observed_at: datetime = field(default_factory=lambda: datetime.now(UTC))
    # 工具输出是不可信数据：调用方必须包裹后再进提示。
    # 默认值来自 ``ToolSpec.output_untrusted``（内置只读工具置 False，
    # 外部数据工具保持 True），由 ``ToolRegistry._execute`` 填入。
    untrusted: bool = True


ToolHandler = Callable[[dict[str, Any]], Awaitable[str]]
WatchVideo = Callable[[str, list[str]], Awaitable[dict[str, object]]]


@dataclass(frozen=True)
class QueryAssembly:
    """Local assembly only. No arguments, bound material or executable handles."""

    tool_id: str
    wire_name: str
    source: str
    version: str | None
    registered: bool
    model_callable: bool


class ToolRegistry:
    """白名单工具注册表。工具由主程序显式装配，不热加载任意代码。"""

    def __init__(self, *, allow_irreversible: bool = False) -> None:
        self._specs: dict[str, ToolSpec] = {}
        self._handlers: dict[str, ToolHandler] = {}
        self._conditional_queries: set[str] = set()
        self._allow_irreversible = allow_irreversible

    def register(
        self,
        spec: ToolSpec,
        handler: ToolHandler,
        *,
        allow_irreversible: bool | None = None,
        replace: bool = False,
    ) -> None:
        """注册一个工具。

        ``replace`` 只给本轮临时账本用（同一工具 id 在本轮重新装配一次），
        默认仍禁止覆盖已有工具，避免全局注册表被无声替换。

        ``allow_irreversible`` 是**逐次**的显式授权，默认 ``None`` = 用注册表级的开关（``ToolRegistry(allow_irreversible=...)``）。

        为什么需要它：注册表级的开关一开，**之后任何**不可逆工具都能注册进来；
        而真正要表达的是"这一个工具已经过评审、允许存在"。逐次的写法让授权
        落在注册那一行上——审计时一眼能看出"是谁批准了哪个不可逆工具"，
        而不是"某个地方开过总开关"。

        它**不是**绕过确认：下面那条"必须 requires_confirmation"仍然生效，
        权限硬门（`manage.call_tool` 的 PolicyGate）也照旧。
        """
        if spec.tool_id in self._specs and not replace:
            raise ValueError(f"工具已注册: {spec.tool_id}")
        if not callable(handler):
            raise ValueError(f"工具缺少处理器: {spec.tool_id}")
        authorized = self._allow_irreversible if allow_irreversible is None else allow_irreversible
        if spec.risk in {ToolRisk.irreversible, ToolRisk.external_publish} and not authorized:
            raise PermissionError(
                f"{spec.risk.value} 工具默认不允许注册（需要显式授权与审计）"
            )
        if spec.risk in {ToolRisk.irreversible, ToolRisk.external_publish} and (
            not spec.requires_confirmation
        ):
            raise ValueError("不可逆/公开发布工具必须要求确认")
        self._specs[spec.tool_id] = spec
        self._handlers[spec.tool_id] = handler

    def fork(self) -> ToolRegistry:
        """Copy the registry before adding handlers that belong to just one turn."""
        result = ToolRegistry(allow_irreversible=self._allow_irreversible)
        result._specs.update(self._specs)
        result._handlers.update(self._handlers)
        result._conditional_queries.update(self._conditional_queries)
        return result

    def query_assembly(self) -> tuple[QueryAssembly, ...]:
        """Inspect this registry without evaluating factories or granting execution."""
        result = []
        for key in BUILTIN_QUERY_IDS:
            spec = self.spec(key)
            bound = spec is not None and callable(self._handlers.get(key))
            result.append(QueryAssembly(
                tool_id=key,
                wire_name=TOOL_WIRE_NAMES[key],
                source="turn" if key == WEB_SEARCH_TOOL_ID else "default",
                version=spec.version if spec else None,
                registered=bound,
                model_callable=bool(bound and spec and spec.model_callable),
            ))
        return tuple(result)

    def builtin_binding(self, key: str) -> str:
        """Distinguish an intentionally unbound query from a missing handler."""
        wire = TOOL_WIRE_NAMES.get(key)
        if wire and wire != key and wire in self._specs:
            return "conflict"
        spec = self.spec(key)
        if spec is None and key not in self._handlers:
            if key in self._conditional_queries or key == WEB_SEARCH_TOOL_ID:
                return "conditional"
            return "missing"
        if spec is None or not callable(self._handlers.get(key)):
            return "missing"
        if spec.tool_id != key or (key in MANUAL_TOOL_IDS and spec.model_callable):
            return "conflict"
        return "bound"

    def list_specs(self) -> list[ToolSpec]:
        return sorted(self._specs.values(), key=lambda s: s.tool_id)

    def spec(self, tool_id: str) -> ToolSpec | None:
        """按 id 取声明；没有就返回 ``None``（不抛：调用方要区分"未注册"）。"""
        return self._specs.get(tool_id)

    def list_model_tools(self) -> list[ToolSpec]:
        """**对模型开放**的工具清单（``model_callable=True`` 的子集）。

        排序保证同一份注册表每轮发出的 schema 顺序稳定——顺序抖动会让
        供应商侧的提示词缓存失效，也会让"这轮发了什么"没法逐字节对比。
        """
        return [spec for spec in self.list_specs() if spec.model_callable]

    async def call(
        self,
        tool_id: str,
        args: dict[str, Any],
        *,
        confirmed: bool = False,
        internal_call_id: str | None = None,
    ) -> ToolResult:
        """执行一次工具调用（成功输出截到 8000 字符）。

        行为与改动前一致；新增的 ``internal_call_id`` 见 :meth:`call_untruncated`。
        """
        return await self._execute(
            tool_id,
            args,
            confirmed=confirmed,
            internal_call_id=internal_call_id,
            output_limit=8000,
        )

    async def call_untruncated(
        self,
        tool_id: str,
        args: dict[str, Any],
        *,
        confirmed: bool = False,
        internal_call_id: str | None = None,
    ) -> ToolResult:
        """与 :meth:`call` 相同，但**保留完整输出**（不截断）。

        ## 为什么不能"先 call 再截"

        注册表这句 ``output[:8000]`` 是**无提示**截断：模型拿到被砍过的文本，
        却没有任何"这里被砍了"的标记，于是会照着半句话下结论。回灌给模型的
        结果必须有 ``truncated=true`` 这个**显式**字段（见 ``kernel/turn.py``
        的结果编码器），所以调用方需要拿到完整输出，自己按单工具上限截并标记。

        ## 为什么不是"重跑一次 handler 拿完整结果"

        那是**错的**：``clock.now`` 会变，命令会重跑，有副作用的工具会执行两次。
        截断与执行是同一个动作的两个出口——所以这里和 :meth:`call` 共用一个
        执行体 ``_execute``，只把上限参数换掉。**handler 只被调用一次。**

        ``internal_call_id`` 是编排层给的**执行审计 ID**（可选）。不给就自己生成。
        它区别于供应商的 ``tool_call_id``：那是协议配对键，这里是执行审计键。
        两者由编排层保存映射，**不能用内部 ID 冒充 provider ID**——注册表既不知道
        也不该知道供应商协议。
        """
        return await self._execute(
            tool_id,
            args,
            confirmed=confirmed,
            internal_call_id=internal_call_id,
            output_limit=None,
        )

    async def _execute(
        self,
        tool_id: str,
        args: dict[str, Any],
        *,
        confirmed: bool,
        internal_call_id: str | None,
        output_limit: int | None,
    ) -> ToolResult:
        """唯一的执行体。``output_limit=None`` = 不截断。"""
        spec = self._specs.get(tool_id)
        call_id = internal_call_id or new_id("call")
        if spec is None:
            return ToolResult(
                tool_id=tool_id,
                call_id=call_id,
                outcome=ToolOutcome.unsupported,
                output="",
                detail=f"工具未注册: {tool_id}",
                # 未注册 = 我们完全不知道它是什么，按最不可信处理
                untrusted=True,
            )
        if spec.requires_confirmation and not confirmed:
            return ToolResult(
                tool_id=tool_id,
                call_id=call_id,
                outcome=ToolOutcome.needs_confirmation,
                output="",
                detail="该动作需要用户明确确认后才能执行",
                untrusted=spec.output_untrusted,
            )
        handler = self._handlers[tool_id]
        try:
            output = await asyncio.wait_for(handler(args), timeout=spec.timeout_seconds)
        except TimeoutError:
            return ToolResult(
                tool_id=tool_id,
                call_id=call_id,
                outcome=ToolOutcome.timeout,
                output="",
                detail=f"工具执行超时（{spec.timeout_seconds}s）",
                untrusted=spec.output_untrusted,
            )
        except Exception as exc:  # noqa: BLE001 - 工具边界统一归类
            return ToolResult(
                tool_id=tool_id,
                call_id=call_id,
                outcome=ToolOutcome.failed,
                output="",
                detail=str(exc)[:300],
                # 异常文本可能夹带外部数据（比如子进程的 stderr），
                # 所以它跟随 spec 的可信性判断，而不是一律 True/False。
                untrusted=spec.output_untrusted,
            )
        return ToolResult(
            tool_id=tool_id,
            call_id=call_id,
            outcome=ToolOutcome.succeeded,
            output=output if output_limit is None else output[:output_limit],
            untrusted=spec.output_untrusted,
        )


# ------------------------------------------------------------------ 内置只读工具


async def _clock_tool(args: dict[str, Any]) -> str:
    """读当前时间。``tz`` 可以是 IANA 时区名；不给就是 UTC。

    为什么要看 ``tz``：schema 里声明了它，处理函数就必须**真的用它**，
    否则模型传了 ``Asia/Shanghai`` 却拿到 UTC 时间——schema 与行为不一致，
    而模型没法从结果里看出这一点（它只看到"当前 UTC 时间"）。非法时区名
    直接报错（成为一条明确的失败回执），而不是静默退回 UTC。
    """
    from datetime import datetime
    from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

    raw_tz = str(args.get("tz") or "").strip()
    if raw_tz:
        try:
            now = datetime.now(ZoneInfo(raw_tz))
        except (ZoneInfoNotFoundError, ValueError) as exc:
            raise ValueError(f"未知时区: {raw_tz}") from exc
        return f"{raw_tz} 当前时间：{now.isoformat()}"
    now = datetime.now(UTC)
    return f"当前 UTC 时间：{now.isoformat()}"


async def _echo_tool(args: dict[str, Any]) -> str:
    """诊断用：回显参数（不执行任何外部动作）。"""
    return str(args.get("text", ""))[:500]


def _safe_command_tool(allowed: set[str]) -> ToolHandler:
    """只读命令执行器：只允许白名单命令的第一个词，且不接受 shell 元字符。

    这是"受限执行"的示例实现；真实部署应放进独立沙箱进程。
    """

    async def handler(args: dict[str, Any]) -> str:
        raw = str(args.get("command", ""))
        if any(ch in raw for ch in "|&;><`$()"):
            raise ValueError("命令包含 shell 元字符，已拒绝")
        parts = shlex.split(raw)
        if not parts:
            raise ValueError("命令为空")
        if parts[0] not in allowed:
            raise ValueError(f"命令不在白名单: {parts[0]}")
        proc = await asyncio.create_subprocess_exec(
            *parts,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.STDOUT,
        )
        out, _ = await proc.communicate()
        return out.decode("utf-8", "replace")[:4000]

    return handler


# ------------------------------------------------------------------ 撤回（不可逆）


class RecallToolError(RuntimeError):
    """撤回工具拿不到执行条件（没会话、没连接器）。

    **不是**撤回失败：这类错误发生在发 action 之前，语义是"这次撤不了"。
    单独一个类型，是为了让 handler 能把它翻译成人话而不是抛栈。
    """


async def _recall_tool(args: dict[str, Any]) -> str:
    """``message.recall`` 的处理器：撤回**她自己**的一条消息。

    ## 这个 handler 只有一条执行路径

    它**不自己判**归属/已送达/时间窗/频次/对象，而是直接调
    :func:`ling.domains.conversation.recall.resolve_recall_target` +
    :func:`perform_recall` —— 也就是 ``POST /v1/sessions/{id}/messages/{mid}/recall``
    背后的同一套检查。注册表仅在用户确认手动操作或旧提议时允许调用。
    自主撤回在对话内核处理，不传 ``confirmed=True`` 给工具。

    ``message_id``（必需）：服务端解析并绑定到会话的本地消息 id。
    ``window_id``（必需）：会话 id —— 撤回必须限定在某个窗口内，
    不接受"随便哪条她说的"（那会跨会话撤）。
    ``connector``（必需，非 JSON）：连接器实例。由调用方注入，**不从参数里读**：
    参数来自模型/请求体，让它们指定连接器等于让调用方决定"发到哪个平台"。
    """
    from ling.domains.conversation.recall import (
        RecallRejected,
        perform_recall,
        resolve_recall_target,
    )

    window_id = str(args.get("window_id") or "").strip()
    message_id = str(args.get("message_id") or "").strip()
    connector = args.get("connector")
    if not window_id:
        raise RecallToolError("不知道在哪个会话里撤回")
    if not message_id:
        raise RecallToolError("没有说要撤回哪一条")
    if connector is None:
        # 纯 Web 会话没有连接器：平台上没有可撤的东西。
        # 这条**不算失败**——如实说"这个接入方式不支持撤回"。
        return "这个接入方式不支持撤回（平台上没有这条消息）"

    session = args.get("session")
    if session is None:
        raise RecallToolError("撤回需要数据库会话")

    try:
        target = await resolve_recall_target(
            session, window_id=window_id, message_id=message_id
        )
    except RecallRejected as rejected:
        # 五道闸拒了：**平台一次 action 都没收到**。人话直出，不带原因码。
        raise RecallToolError(rejected.note) from rejected

    outcome = await perform_recall(session, connector=connector, target=target)
    # ``outcome.note`` 已经是人话（`RECALL_RESULT_NOTES`），
    # 且 ``uncertain`` 说的是"没拿到回执，不确定是否撤回成功"——**不是成功**。
    return outcome.note


_KNOWLEDGE_RESULT_CHARS = 3000
_KNOWLEDGE_CLAIM_CHARS = 600
_KNOWLEDGE_QUERY_CHARS = 200
_MEDIA_REF_CHARS = 16


async def _search_knowledge(
    args: dict[str, Any], *, audience: AudienceSnapshot, context_sources: set[str] | None = None,
) -> str:
    from sqlalchemy.exc import SQLAlchemyError

    from ling.domains.knowledge.service import KnowledgeService
    from ling.infra.db import session_scope

    query = args["query"].strip()
    if not query or len(query) > _KNOWLEDGE_QUERY_CHARS:
        raise ValueError(f"查询词长度应为 1 到 {_KNOWLEDGE_QUERY_CHARS} 字符")
    try:
        async with session_scope() as session:
            matches = await KnowledgeService(session).search_for_audience(query, audience=audience)
    except SQLAlchemyError as exc:
        raise RuntimeError("本地知识库查询失败") from exc

    items: list[dict[str, str | None]] = []
    truncated = False
    for match in matches:
        item = {
            "item_id": match.item_id,
            "topic": match.topic,
            "claim": match.claim[:_KNOWLEDGE_CLAIM_CHARS],
            "source_url": match.source_url,
            "source_kind": match.source_kind,
            "observed_at": match.observed_at.isoformat(),
            "valid_until": match.valid_until.isoformat() if match.valid_until else None,
        }
        # 用较长的 false 预留标志位，保证截断后仍返回完整 JSON。
        candidate = json.dumps({"items": [*items, item], "truncated": False}, ensure_ascii=False)
        if len(candidate) > _KNOWLEDGE_RESULT_CHARS:
            truncated = True
            break
        items.append(item)
        if context_sources is not None:
            context_sources.add(f"knowledge:{match.item_id}")
        truncated |= len(match.claim) > _KNOWLEDGE_CLAIM_CHARS
    return json.dumps({"items": items, "truncated": truncated}, ensure_ascii=False)


async def _watch_video(
    args: dict[str, Any], *, window_id: str, watch_video: WatchVideo,
    context_sources: set[str] | None = None,
) -> str:
    ref = args["ref"].strip()
    if not ref or len(ref) > _MEDIA_REF_CHARS:
        raise ValueError(f"视频引用长度应为 1 到 {_MEDIA_REF_CHARS} 字符")
    result = await watch_video(window_id, [ref])
    observation = str(result.get("observed") or "").strip()
    if not observation:
        reason = str(result.get("skipped") or "视频没有成功读取").strip()
        raise RuntimeError(reason[:300])
    evidence_ids = result.get("evidence_ids")
    if context_sources is not None and isinstance(evidence_ids, list):
        context_sources.update(f"media:{key}" for key in evidence_ids if isinstance(key, str))
    return json.dumps(
        {"ref": ref, "observation": observation, "reads": int(cast(int, result.get("reads") or 0))},
        ensure_ascii=False,
    )


def _memory_source_tool(
    audience: AudienceSnapshot, sources: dict[str, MemoryHit], *, context_sources: set[str] | None = None,
) -> ToolHandler:
    available = dict(sources)
    used = False

    async def handler(args: dict[str, Any]) -> str:
        from ling.domains.memory.service import MemoryService
        from ling.infra.db import session_scope
        from ling.settings.service import published_memory_policy

        nonlocal used
        hit = available.get(args["ref"])
        if hit is None or used:
            raise ValueError("请使用本轮记忆里的编号，每轮可补查一次。")
        used = True
        async with session_scope() as session:
            service = MemoryService(session, policy=await published_memory_policy(session))
            messages = await service.read_source(hit, audience=audience, context_sources=context_sources)
        # Keep the entire JSON result inside the tool output budget, including escapes.
        while messages:
            data = json.dumps({"messages": messages}, ensure_ascii=False)
            if len(data) <= 1_200:
                return data
            last = messages[-1]
            text = str(last["text"])
            if not text:
                messages.pop()
                continue
            last["text"] = text[:len(text) // 2]
            last["truncated"] = True
        return '{"messages":[]}'

    return handler


@dataclass(frozen=True)
class _QueryFactory:
    tool_id: str
    available: bool
    build: Callable[[str], tuple[ToolSpec, ToolHandler]]


def _bind_queries(registry: ToolRegistry, factories: tuple[_QueryFactory, ...]) -> None:
    # Web search needs per-turn sources and an authorization callback. It is
    # deliberately registered outside this factory, after the audience check.
    expected = set(BUILTIN_QUERY_IDS) - {WEB_SEARCH_TOOL_ID}
    names = query_wire_names(entry.tool_id for entry in factories)
    if expected != names.keys():
        raise ValueError(f"内置查询工厂与声明不匹配: {sorted(expected ^ names.keys())}")
    for entry in factories:
        if not callable(entry.build):
            raise ValueError(f"内置查询缺少工厂: {entry.tool_id}")
        if not entry.available:
            registry._conditional_queries.add(entry.tool_id)
        else:
            binding = entry.build(entry.tool_id)
            if not isinstance(binding, tuple) or len(binding) != 2:
                raise ValueError(f"内置查询工厂没有返回工具: {entry.tool_id}")
            spec, handler = binding
            if not isinstance(spec, ToolSpec) or spec.tool_id != entry.tool_id or spec.risk != ToolRisk.read_only:
                raise ValueError(f"内置查询工厂返回错误声明: {entry.tool_id}")
            registry.register(spec, handler)


def build_default_registry(
    *,
    allow_irreversible: bool = False,
    include_recall: bool = True,
    knowledge_audience: AudienceSnapshot | None = None,
    current_fact_lookup: ToolHandler | None = None,
    shared_arrangement_lookup: ToolHandler | None = None,
    experience_lookup: ToolHandler | None = None,
    memory_sources: dict[str, MemoryHit] | None = None,
    media_window_id: str | None = None,
    watch_video: WatchVideo | None = None,
    context_sources: set[str] | None = None,
) -> ToolRegistry:
    """默认工具集：只读/诊断 + 撤回（不可逆，需确认）。

    ``message.recall`` 用于手动操作和历史提议，要求用户确认，不开放原生模型调用。
    对话中的自主撤回只接受本轮绑定的短号，不能用模型提供的本地消息 ID 调用这里。

    ``include_recall=False`` 是给"明确不要这个能力"的部署留的开关；默认开。
    """
    registry = ToolRegistry(allow_irreversible=allow_irreversible)

    def clock(tool_id: str) -> tuple[ToolSpec, ToolHandler]:
        return (
            ToolSpec(
                tool_id=tool_id,
                version="1.0.0",
                description="读取当前时间（只读）",
                risk=ToolRisk.read_only,
                requires_confirmation=False,
                reversible=True,
                # 三条判据（缺一条都不该开放）：只读、无副作用、幂等。
                # `diagnostics.echo` 虽然也只读，但它的输出是**模型自己给的输入**，
                # 开放它等于让模型在两步之间"回声"自己的参数，没有信息增量，
                # 反而给"伪造一次成功调用"提供了形状。`shell.readonly` 能读宿主机
                # 状态，需要单独评审。`message.recall` 走确认回路。
                model_callable=True,
                # 本机时钟，不是第三方数据
                output_untrusted=False,
                # 参数 schema 必须**真实**：原来是空 dict，而空 schema 在官方
                # 形状里等于"任意参数"，模型会照着自己编的 key 传值，
                # 校验层只认 ``tz``，于是它收到的错误与它看到的不一致。
                input_schema={
                    "type": "object",
                    "properties": {
                        "tz": {
                            "type": "string",
                            "description": "IANA 时区名，例如 Asia/Shanghai；留空表示 UTC",
                        },
                    },
                    "required": [],
                },
            ),
            _clock_tool,
        )

    def knowledge(tool_id: str) -> tuple[ToolSpec, ToolHandler]:
        assert knowledge_audience is not None
        return (
            ToolSpec(
                tool_id=tool_id,
                version="1.0.0",
                description="按关键词补查本地知识库，最多返回三条当前可读的资料及来源。",
                risk=ToolRisk.read_only,
                requires_confirmation=False,
                reversible=True,
                model_callable=True,
                model_result_chars=_KNOWLEDGE_RESULT_CHARS,
                input_schema={
                    "type": "object",
                    "properties": {
                        "query": {
                            "type": "string",
                            "minLength": 1,
                            "maxLength": _KNOWLEDGE_QUERY_CHARS,
                            "description": "要补查的主题或关键词",
                        },
                    },
                    "required": ["query"],
                },
            ),
            partial(_search_knowledge, audience=knowledge_audience, context_sources=context_sources),
        )

    # These personal fields have a scoped, sourced read path. The model may
    # translate a paraphrase into a field, but not choose a different account.
    fact_fields = {
        "works_at": "任职地点", "lives_in": "住处", "name": "姓名", "birthday": "生日",
        "has_pet": "宠物", "ongoing_project": "正在做的项目",
    }

    def fact(tool_id: str) -> tuple[ToolSpec, ToolHandler]:
        assert current_fact_lookup is not None
        return (
            ToolSpec(
                tool_id=tool_id,
                version="1.0.0",
                description=(
                    "按问题的含义补查当前说话人本人仍有效的事实。不要用来回答你自己、其他人或过去的情况。"
                    "没有结果时表示缺少这类记录。用当前对话确认发生的变化。"
                ),
                risk=ToolRisk.read_only,
                requires_confirmation=False,
                reversible=True,
                model_callable=True,
                input_schema={
                    "type": "object",
                    "properties": {"slot": {
                        "type": "string",
                        "enum": list(fact_fields),
                        "description": "，".join(f"{key} 为{label}" for key, label in fact_fields.items()),
                    }},
                    "required": ["slot"],
                    "additionalProperties": False,
                },
            ),
            current_fact_lookup,
        )

    def arrangement(tool_id: str) -> tuple[ToolSpec, ToolHandler]:
        assert shared_arrangement_lookup is not None
        return (
            ToolSpec(
                tool_id=tool_id,
                version="1.0.0",
                description="补查本群有来源的共同约定，可问原始安排、现在的安排或是否完成。",
                risk=ToolRisk.read_only,
                requires_confirmation=False,
                reversible=True,
                model_callable=True,
                input_schema={
                    "type": "object",
                    "properties": {"query": {"type": "string", "minLength": 1, "maxLength": 160}},
                    "required": ["query"],
                    "additionalProperties": False,
                },
            ),
            shared_arrangement_lookup,
        )

    def source(tool_id: str) -> tuple[ToolSpec, ToolHandler]:
        assert memory_sources and knowledge_audience is not None
        return (
            ToolSpec(
                tool_id=tool_id,
                version="1.0.0",
                description=(
                    "对方追问确切细节时，按本轮记忆的编号补查一小段原话。"
                    "每轮可查一次，平常接话可直接用大意。"
                ),
                risk=ToolRisk.read_only,
                requires_confirmation=False,
                reversible=True,
                model_callable=True,
                model_result_chars=1_200,
                input_schema={
                    "type": "object",
                    "properties": {"ref": {
                        "type": "string",
                        "enum": list(memory_sources),
                        "description": "本轮记忆里显示的编号",
                    }},
                    "required": ["ref"],
                    "additionalProperties": False,
                },
            ),
            _memory_source_tool(
                knowledge_audience, memory_sources, context_sources=context_sources,
            ),
        )

    def experience(tool_id: str) -> tuple[ToolSpec, ToolHandler]:
        assert experience_lookup is not None
        return (
            ToolSpec(
                tool_id=tool_id,
                version="1.0.0",
                description="按话题和日期补查原话，或用 past 核对说话人本人过去的事实、current 核对现状。",
                risk=ToolRisk.read_only,
                requires_confirmation=False,
                reversible=True,
                model_callable=True,
                model_result_chars=MEMORY_EXPERIENCE_RESULT_CHARS,
                input_schema={
                    "type": "object",
                    "properties": {
                        "query": {"type": "string", "minLength": 1, "maxLength": 160},
                        "mode": {"type": "string", "enum": ["originals", "past", "current"]},
                        "slot": {"type": "string", "enum": ["likes", *fact_fields]},
                        "date": {"type": "string", "description": "要核对的 UTC 日期 YYYY-MM-DD"},
                    },
                    "required": ["query"],
                    "additionalProperties": False,
                },
            ),
            experience_lookup,
        )

    def video(tool_id: str) -> tuple[ToolSpec, ToolHandler]:
        assert media_window_id and watch_video is not None
        return (
            ToolSpec(
                tool_id=tool_id,
                version="1.0.0",
                description=(
                    "读取当前会话中提示已列出的一个视频短引用。只使用提示中出现的引用。"
                    "结果是视觉模型对视频内容的推断，不是已核实的外部事实。"
                ),
                risk=ToolRisk.read_only,
                requires_confirmation=False,
                reversible=True,
                model_callable=True,
                output_untrusted=True,
                timeout_seconds=190.0,
                model_result_chars=3000,
                input_schema={
                    "type": "object",
                    "properties": {
                        "ref": {
                            "type": "string",
                            "minLength": 1,
                            "maxLength": _MEDIA_REF_CHARS,
                            "description": "提示中当前会话视频行显示的短引用",
                        },
                    },
                    "required": ["ref"],
                },
            ),
            partial(
                _watch_video, window_id=media_window_id, watch_video=watch_video,
                context_sources=context_sources,
            ),
        )

    readable = knowledge_audience is not None and knowledge_audience.allows_long_term_memory()
    _bind_queries(registry, (
        _QueryFactory(CLOCK_NOW_TOOL_ID, True, clock),
        _QueryFactory(KNOWLEDGE_SEARCH_TOOL_ID, readable, knowledge),
        _QueryFactory(MEMORY_CURRENT_FACT_TOOL_ID, readable and current_fact_lookup is not None, fact),
        _QueryFactory(MEMORY_SHARED_ARRANGEMENT_TOOL_ID, readable and shared_arrangement_lookup is not None, arrangement),
        _QueryFactory(MEMORY_SOURCE_TOOL_ID, readable and bool(memory_sources), source),
        _QueryFactory(MEMORY_EXPERIENCE_TOOL_ID, readable and experience_lookup is not None, experience),
        _QueryFactory(MEDIA_WATCH_VIDEO_TOOL_ID, bool(media_window_id) and watch_video is not None, video),
    ))
    registry.register(
        ToolSpec(
            tool_id=ECHO_TOOL_ID,
            version="1.0.0",
            description="回显参数，用于链路诊断（不执行外部动作）",
            risk=ToolRisk.read_only,
            requires_confirmation=False,
            reversible=True,
        ),
        _echo_tool,
    )
    registry.register(
        ToolSpec(
            tool_id=SHELL_TOOL_ID,
            version="1.0.0",
            description="执行白名单只读命令（date/uptime/whoami）",
            risk=ToolRisk.read_only,
            requires_confirmation=False,
            reversible=True,
            timeout_seconds=10.0,
        ),
        _safe_command_tool({"date", "uptime", "whoami"}),
    )
    if include_recall:
        # 撤回是**不可逆**工具，注册表默认拒绝它（见 `ToolRegistry.register`）。
        # 这里把 allow_irreversible 显式打开一次——不是绕过闸门，而是"这个具体
        # 工具已经过评审、确认可以存在"：它仍然要求确认、仍然过权限硬门
        # （`manage.call_tool` 的 PolicyGate）、仍然走完整五道闸。
        registry.register(
            ToolSpec(
                tool_id=RECALL_TOOL_ID,
                version="1.0.0",
                description=(
                    "手动撤回她自己发出去的一条消息。此工具由用户确认后执行。"
                    "只在她自己的发言、有真实送达回执、且在平台撤回时间窗内时可用"
                ),
                risk=ToolRisk.irreversible,
                requires_confirmation=True,
                reversible=False,
                # 撤回是"发一条平台 action"，比只读命令慢，但远快于 15 秒。
                timeout_seconds=20.0,
                idempotent=True,
                input_schema={
                    "type": "object",
                    "properties": {
                        "message_id": {
                            "type": "string",
                            "description": "当前窗口中待撤回的本地消息 ID，不能传模型使用的临时短号",
                        },
                        "reason": {
                            "type": "string",
                            "description": "可选：为什么要撤回（只用于审计，不发给平台）",
                            "maxLength": 200,
                        },
                    },
                    "required": ["message_id"],
                },
            ),
            _recall_tool,
            allow_irreversible=True,
        )
    return registry


__all__ = [
    "CLOCK_NOW_TOOL_ID",
    "KNOWLEDGE_SEARCH_TOOL_ID",
    "MEMORY_CURRENT_FACT_TOOL_ID",
    "MEMORY_EXPERIENCE_TOOL_ID",
    "MEMORY_SHARED_ARRANGEMENT_TOOL_ID",
    "MEMORY_SOURCE_TOOL_ID",
    "MEDIA_WATCH_VIDEO_TOOL_ID",
    "RECALL_TOOL_ID",
    "QueryAssembly",
    "RecallToolError",
    "ToolHandler",
    "ToolOutcome",
    "ToolRegistry",
    "ToolResult",
    "ToolRisk",
    "ToolSpec",
    "build_default_registry",
]
