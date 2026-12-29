"""OpenAI 兼容接口适配器（真实供应商路径）。

支持任何暴露 ``/chat/completions`` 的服务：OpenAI、DeepSeek、Moonshot、vLLM、Ollama
的 OpenAI 兼容端点等。**能力必须逐型号探测**：这里只声明协议层的流式与用量解析，
不保证对方支持工具、结构化输出、视觉或音频。

## 工具回路（本期只做 Chat Completions 这一种 wire）

请求侧按官方形状发 ``tools`` / ``tool_choice`` / ``parallel_tool_calls``；
回灌时先回放 assistant 的 ``tool_calls``，再逐条发
``{"role":"tool","tool_call_id":<provider_call_id>,"content":...}``。

响应侧的流式形状是：``choices[0].delta.tool_calls[i]`` 是**对象数组**，
每个分片只带部分字段——``index`` 首先出现（它是装配键），``id``/``type``
通常只在第一片，``function.name`` 可能被切成多片，``function.arguments``
是**字符串分片**、必须按 index 拼接后才能 ``json.loads``。

**未实现的供应商**（本期明确不做，不允许用文本标签退化顶替）：

- Responses API（``chat_responses.py``）：回灌形状是
  ``{"type":"function_call_output","call_id":...}``，不是 ``role:"tool"``。
- Anthropic Messages（``anthropic.py``）：回灌是 user 消息里的
  ``{"type":"tool_result","tool_use_id":...}`` content block。

这两个适配器目前**既不发 ``tools``，也不解析工具事件**。当主对话绑到它们时，
编排层会给这一轮做 ``tool_set_unavailable`` 标记（见 ``kernel/turn.py``）：
让模型知道"这一轮没有可调用的工具"，而不是让它把查询结果写成文本标签。
"""

from __future__ import annotations

import json
from collections.abc import AsyncIterator, Callable
from typing import Any, NamedTuple

import httpx

from ling.models.http_evidence import observe_http, observe_stream
from ling.models.request_limits import check_input_size
from ling.models.tool_wire import (
    ToolEndpointRejected,
    ToolStreamError,
    check_tools_error,
    explicit_tool_error,
    safe_error_object,
    wire_attempt,
    wire_finished,
    wire_state,
)
from ling.ports.model import (
    DEFAULT_MODEL_TIMEOUT_SECONDS,
    ModelChunk,
    ModelChunkKind,
    ModelError,
    ModelErrorKind,
    ModelNotFoundError,
    ModelRequest,
    ModelUsageTracker,
    ProbeResult,
    ProviderKind,
    ToolCall,
    Usage,
    media_request_error,
)
from ling.ports.tool_ids import TOOL_IDS_BY_WIRE_NAME as _TOOL_IDS_BY_WIRE_NAME
from ling.ports.tool_ids import TOOL_WIRE_NAMES as _TOOL_WIRE_NAMES


class _InvalidToolFragment(ValueError):
    """流已涉及工具，不能按尚未输出的普通请求切换备用。"""


class _Frame(NamedTuple):
    data: dict[str, Any]
    has_tools: bool


def _object(data: str) -> _Frame | None:
    # JSON 默认只保留重名字段的最后一个值，装配时已无法发现相互矛盾的 id 或参数。
    duplicate = False
    tool_delta = tool_end = None

    def fields(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
        nonlocal duplicate, tool_delta, tool_end
        obj = dict(pairs)
        duplicate |= len(obj) != len(pairs)
        if obj.get("tool_calls") is not None:
            duplicate |= tool_delta is not None
            tool_delta = obj
        if obj.get("finish_reason") == "tool_calls":
            duplicate |= tool_end is not None
            tool_end = obj
        return obj

    try:
        value = json.loads(data, object_pairs_hook=fields)
    except (ValueError, RecursionError):
        return None
    valid = isinstance(value, dict) and _valid_choices(value.get("choices"))
    has_tools = tool_delta is not None or tool_end is not None
    if has_tools:
        if duplicate or not valid or value.get("error") is not None:
            raise _InvalidToolFragment
        # 只有该候选的 delta 能提出工具，只有候选自身能确认结束。
        choices = value.get("choices") or []
        if (
            len(choices) != 1
            or (tool_delta is not None and tool_delta is not choices[0].get("delta"))
            or (tool_end is not None and tool_end is not choices[0])
        ):
            raise _InvalidToolFragment
    return _Frame(value, has_tools) if valid else None


async def _stream_frames(response: httpx.Response) -> AsyncIterator[_Frame | None]:
    """兼容每行一个对象和同一 SSE 事件内的多行 data，损坏的事件交给调用方拒绝。"""
    parts: list[str] = []
    async for line in response.aiter_lines():
        line = line.strip()
        if not line and parts:
            yield _object("\n".join(parts))
            parts.clear()
        if not line.startswith("data:"):
            continue
        data = line[5:].strip()
        if data == "[DONE]":
            break
        if not parts and data.lower() in {"", "ping", "[ping]", "heartbeat", "keep-alive"}:
            continue
        # 有些兼容端点的完整对象之间没有空行。只缓存可能跨行的对象。
        if not parts and (frame := _object(data)) is not None:
            yield frame
        else:
            parts.append(data)
    if parts:
        yield _object("\n".join(parts))


def _valid_choices(choices: object) -> bool:
    if choices is None:
        return True  # 用量、心跳或单独的错误事件
    if not isinstance(choices, list):
        return False
    for choice in choices:
        if not isinstance(choice, dict) or not isinstance(choice.get("finish_reason"), str | None):
            return False
        delta = choice.get("delta")
        if delta is None:
            continue
        if not isinstance(delta, dict) or not isinstance(delta.get("content"), str | None):
            return False
    return True


def _raise_known_api_error(error: object) -> None:
    """Only use machine-readable codes, never echo provider text or credentials."""
    if not isinstance(error, dict):
        return
    code = error.get("code")
    if code == "model_not_found":
        raise ModelNotFoundError()
    if code in ("invalid_api_key", "invalid_authentication", "permission_denied"):
        raise ModelError(ModelErrorKind.auth, "供应商鉴权失败", retriable=False)


class OpenAICompatibleProvider(ModelUsageTracker):
    provider_id: str
    kind: ProviderKind

    def __init__(
        self,
        *,
        provider_id: str,
        base_url: str,
        api_key: str | None,
        kind: ProviderKind = ProviderKind.openai_compatible,
        timeout_seconds: float = DEFAULT_MODEL_TIMEOUT_SECONDS,
        secret_hint: Callable[[str], str] | None = None,
        # Legacy constructor argument for embedders; adapter codec support is independent of upstream acceptance.
        native_tools: bool = False,
    ) -> None:
        self.provider_id = provider_id
        self.kind = kind
        self.supports_native_tools = True  # legacy setting described the endpoint, not user authorization
        self._base_url = base_url.rstrip("/")
        self._api_key = api_key
        self._timeout = timeout_seconds
        self._usage_unsupported: set[str] = set()
        # 可选：告诉调用方"为什么没有密钥"（没存过 / 解不开）
        self._secret_hint = secret_hint
        super().__init__()

    def _headers(self) -> dict[str, str]:
        headers = {"Content-Type": "application/json"}
        if self._api_key:
            headers["Authorization"] = f"Bearer {self._api_key}"
        return headers

    def _usage(self, usage: dict[str, Any]) -> Usage:
        details = usage.get("prompt_tokens_details") or {}
        cached = self._cached_tokens(details.get("cached_tokens"))
        if cached is None:
            cached = self._cached_tokens(usage.get("prompt_cache_hit_tokens"))
        return Usage(
            prompt_tokens=int(usage.get("prompt_tokens", 0) or 0),
            completion_tokens=int(usage.get("completion_tokens", 0) or 0),
            total_tokens=int(usage.get("total_tokens", 0) or 0),
            cached_tokens=cached,
        )

    async def stream(self, request: ModelRequest) -> AsyncIterator[ModelChunk]:
        self.last_usage = None
        if not self._api_key:
            # 区分两种原因：从来没存过 vs 存过但解不开（根密钥变了）。
            # 统一说"还没有保存密钥"会让后一种用户反复重填也修不好。
            hint = ""
            if self._secret_hint:
                hint = self._secret_hint(self.provider_id)
            if hint == "undecryptable":
                message = (
                    f"供应商 {self.provider_id} 的密钥无法解密："
                    "根密钥不匹配（数据目录是否变过？检查 root.key），"
                    "或需要重新填写密钥"
                )
            else:
                message = f"供应商 {self.provider_id} 还没有保存密钥"
            raise ModelError(ModelErrorKind.missing_secret, message, retriable=False)
        payload: dict[str, Any] = {
            "model": request.model_id,
            "messages": [_encode_message(m) for m in request.messages],
            "stream": True,
        }
        # 温度只在调用方明确给了才发：默认不发，让上游用自己的默认值。
        # 各家为对话调好的默认值通常比我们统一填一个 0.8 更合适。
        if request.temperature is not None:
            payload["temperature"] = request.temperature
        if request.max_tokens:
            payload["max_tokens"] = request.max_tokens
        if request.model_id not in self._usage_unsupported and (
            request.profile.startswith("dialogue")
            or request.profile in {"life.action", "life.plan", "memory.extract", "reflection"}
        ):
            payload["stream_options"] = {"include_usage": True}
        # ---- 工具：**空元组 = 不发这个字段**。
        #
        # 不要改成"总是发一个空数组"：有些兼容端点把 ``tools: []`` 当作
        # "已启用工具模式"，于是开始校验 ``tool_choice`` 甚至直接 400，
        # 而普通对话本来根本不需要这些字段。
        if request.tools:
            payload["tools"] = [_encode_tool(tool) for tool in request.tools]
            if request.tool_choice is not None:
                payload["tool_choice"] = request.tool_choice

        parallel = _encode_parallel_tool_calls(request)
        if parallel is not None:
            payload["parallel_tool_calls"] = parallel

        url = f"{self._base_url}/chat/completions"
        # 流式工具调用的装配器**跨 SSE 行存活**：分片按 ``index`` 累积，
        # 参数到 ``finish_reason`` 才拼完。放在 try 里、每行过一遍，
        # 是因为同一个响应可能先给几个 index 的开头再交错给参数。
        assembler = _ToolCallAssembler()
        finished = False
        wire = wire_attempt(self.provider_id, request, payload, endpoint=url)
        try:
            async with (
                httpx.AsyncClient(timeout=self._timeout) as client,
                observe_stream(
                    client.stream("POST", url, headers=self._headers(), json=payload),
                    timeout=self._timeout, provider_id=self.provider_id, model_id=request.model_id,
                ) as response,
            ):
                    wire_state(wire, "response" if response.status_code < 400 else "http_error", response.status_code)
                    if response.status_code in {401, 403}:
                        raise ModelError(
                            ModelErrorKind.auth,
                            f"供应商 {self.provider_id} 鉴权失败（密钥无效或权限不足）",
                            retriable=False,
                        )
                    if response.status_code == 429:
                        raise ModelError(
                            ModelErrorKind.unavailable,
                            f"供应商 {self.provider_id} 限流，请稍后重试",
                            retriable=True,
                            http_status=response.status_code,
                        )
                    if response.status_code >= 400:
                        if response.status_code < 500 and response.status_code != 408:
                            # Read at most a bounded error prefix for known codes. Arbitrary error
                            # bodies can contain credentials and must not be repeated in exceptions.
                            error_data = await safe_error_object(response)
                            check_input_size(request, response.status_code, error_data)
                            _raise_known_api_error(error_data)
                            # 只接受明确归因。后续独立调用省略此选项，不为统计补发请求。
                            if (
                                response.status_code in (400, 422)
                                and "stream_options" in payload
                                and isinstance(error_data, dict)
                                and error_data.get("param") in ("stream_options", "stream_options.include_usage")
                                and error_data.get("code") in (
                                    "unsupported_parameter", "unknown_parameter", "unsupported_value"
                                )
                            ):
                                self._usage_unsupported.add(request.model_id)
                            check_tools_error(wire,request,error_data,response.status_code)
                        if request.has_media:
                            raise media_request_error(response.status_code)
                        raise ModelError(
                            ModelErrorKind.error,
                            f"供应商返回 HTTP {response.status_code}",
                            retriable=response.status_code >= 500,
                            http_status=response.status_code,
                        )
                    async for frame in _stream_frames(response):
                        if frame is None:
                            if assembler.has_open:
                                raise ToolStreamError(wire, "malformed", assembler.fragments)
                            wire_state(wire, "stream_error")
                            raise ModelError(ModelErrorKind.error, "供应商返回了损坏的响应片段")
                        parsed = frame.data
                        if parsed.get("error") is not None:
                            wire_state(wire, "stream_error")
                            check_input_size(request, None, parsed["error"])
                            _raise_known_api_error(parsed["error"])
                            if request.tools and explicit_tool_error(parsed["error"]):
                                wire_state(wire, "upstream_rejected")
                                raise ToolEndpointRejected()
                            if request.has_media:
                                raise media_request_error()
                            raise ModelError(ModelErrorKind.error, "供应商在响应流中返回错误")
                        usage = parsed.get("usage")
                        if usage:
                            try:
                                self.last_usage = self._usage(usage)
                            except (AttributeError, TypeError, ValueError, OverflowError):
                                # 统计字段解析失败不能把同帧的提案误判为尚未输出。
                                if frame.has_tools or assembler.has_open:
                                    raise _InvalidToolFragment from None
                                raise
                        choices = parsed.get("choices") or []
                        for choice in choices:
                            delta = choice.get("delta") or {}
                            # **顺序不能反**：文本分片与工具分片可能出现在同一
                            # 个 delta 里（混合输出）。先发工具事件，再发文本，
                            # 与供应商给出的字段顺序一致；反过来会让"调用前的
                            # 那句话"排到调用之后。
                            content = delta.get("content")
                            finish = choice.get("finish_reason")
                            events = assembler.feed(delta.get("tool_calls"), finished=finished)
                            if assembler.has_open:
                                # 请求只取一个候选。不同 choice 不能共用工具索引。
                                index = choice.get("index", 0)
                                if len(choices) != 1 or type(index) is not int or index != 0:
                                    raise _InvalidToolFragment
                                if finished and (content or finish):
                                    raise _InvalidToolFragment
                            for event in events:
                                yield event
                            if any(isinstance(delta.get(k), str) and delta[k].strip()
                                   for k in ("reasoning_content", "reasoning")):
                                yield ModelChunk(progress="reasoning")
                            if content:
                                yield ModelChunk(delta=content)
                            if finish:
                                if assembler.has_open != (finish == "tool_calls"):
                                    raise ToolStreamError(wire, finish, assembler.fragments)
                                finished = True
                                if not assembler.has_open:
                                    wire_finished(wire, False)
                                    yield ModelChunk(done=True, finish_reason=finish)
                    if assembler.has_open:
                        if not finished:
                            raise ToolStreamError(wire, None, assembler.fragments)
                        # 用量、心跳可跟在结束帧之后。读完整个响应才交付可执行调用，
                        # 避免后续冲突或损坏到达时，调用方已经拿到完成事件。
                        wire_finished(wire, True)
                        for event in assembler.finalize():
                            yield event
                        yield ModelChunk(done=True, finish_reason="tool_calls")
        except _InvalidToolFragment:
            raise ToolStreamError(wire, "malformed", assembler.fragments) from None
        except httpx.TimeoutException as exc:
            raise ModelError(
                ModelErrorKind.timeout, f"供应商 {self.provider_id} 响应超时", retriable=True
            ) from exc
        except httpx.HTTPError as exc:
            raise ModelError(
                ModelErrorKind.unavailable, f"无法连接供应商 {self.provider_id}（{type(exc).__name__}）", retriable=True
            ) from exc

    async def probe(self) -> ProbeResult:
        """连接检查：拉取模型列表，验证端点与鉴权；不消耗生成额度。"""
        if not self._api_key:
            return ProbeResult(
                ok=False, detail=f"供应商 {self.provider_id} 还没有保存密钥"
            )
        url = f"{self._base_url}/models"
        try:
            async with httpx.AsyncClient(timeout=15.0) as client:
                response = await observe_http(
                    client.get(url, headers=self._headers()), "model", "probe",
                    timeout=15.0, provider_id=self.provider_id,
                )
        except (httpx.TimeoutException, TimeoutError):
            return ProbeResult(ok=False, detail="连接检查超时", inconclusive=True)
        except httpx.HTTPError as exc:
            return ProbeResult(ok=False, detail=f"连接失败: {type(exc).__name__}")
        if response.status_code in {408, 504}:
            return ProbeResult(ok=False, detail=f"连接检查超时（HTTP {response.status_code}）", inconclusive=True)
        if response.status_code == 401:
            return ProbeResult(ok=False, detail="鉴权失败：密钥无效或权限不足")
        if response.status_code >= 400:
            return ProbeResult(
                ok=False, detail=f"端点返回 HTTP {response.status_code}"
            )
        models: list[str] = []
        try:
            data = response.json()
            for item in data.get("data", []):
                mid = item.get("id")
                if mid:
                    models.append(str(mid))
        except (json.JSONDecodeError, AttributeError):
            pass
        return ProbeResult(ok=True, detail="端点可达且鉴权通过", models=models[:50])


__all__ = ["OpenAICompatibleProvider"]


class _ToolCallAssembler:
    """把流式 ``delta.tool_calls`` 分片拼成完整的 :class:`ToolCall` 事件。

    官方的分片契约（每一片都可能只带其中几个字段）：

    - ``index``：装配键。**必须按它归组**，不能按到达顺序——并行时
      index 1 的第一片可能先于 index 0 的第二片到达。
    - ``id`` / ``type``：通常只在第一片出现；缺 ``id`` 时**不能编一个**。
    - ``function.name``：可能被切成多片（例如 ``"clock"`` + ``".now"``）。
    - ``function.arguments``：字符串分片，必须**原样拼接**后再解析。
      在分片中途去 ``json.loads`` 必然失败，所以这里只累积。

    产出的事件序列（对每个 index）：

    1. 第一片带出 ``id`` 或 ``name`` 时：一个 ``kind=tool_call`` 的
       :class:`ModelChunk`，携带 ``ToolCall``（此时 ``arguments`` 可能为空）。
    2. 每个 ``arguments`` 分片：一个 ``tool_arguments_delta``。
    3. ``finalize()``：每 index 一个 ``tool_call_complete``，带最终 ``name``
       与完整 ``arguments``——**这是编排层唯一应当信任的"参数已齐全"信号**。

    「缺 ``id`` 的调用」是真实存在的兼容层行为。这里保留空 ``provider_call_id``
    并在 ``finalize`` 里也产出它：编排层必须能为它生成一条失败回执（"这个调用
    没法配对"），而不是静默丢弃——静默丢弃的后果是下一轮 ``role:"tool"`` 的
    结果数量与 assistant 里的调用对不上，供应商 400，而日志里什么都没有。
    """

    def __init__(self) -> None:
        self.fragments = 0
        self._unindexed = False
        self._entries: dict[int, dict[str, Any]] = {}

    def _entry(self, index: int) -> dict[str, Any]:
        if index not in self._entries:
            self._entries[index] = {"id": "", "name": "", "arguments": ""}
        return self._entries[index]

    def feed(self, deltas: object, *, finished: bool = False) -> list[ModelChunk]:
        """只把同一索引、身份一致的合法分片追加到调用。"""
        if deltas is None:
            return []
        if not isinstance(deltas, list):
            raise _InvalidToolFragment
        out: list[ModelChunk] = []
        for raw in deltas:
            if not isinstance(raw, dict):
                raise _InvalidToolFragment
            index = raw.get("index", 0)
            call_id = raw.get("id")
            function = raw.get("function")
            if (
                type(index) is not int or index < 0
                or not isinstance(call_id, str | None)
                or raw.get("type") not in (None, "function")
                or not isinstance(function, dict | None)
            ):
                raise _InvalidToolFragment
            function = function or {}
            # 已知字段出现在错误层级时不能当作供应商扩展忽略。
            if raw.keys() & {"name", "arguments"} or function.keys() & {"id", "index", "type", "function"}:
                raise _InvalidToolFragment
            name_part = function.get("name")
            args_part = function.get("arguments")
            if not isinstance(name_part, str | None) or not isinstance(args_part, str | None):
                raise _InvalidToolFragment

            # 兼容端点的空占位不占用索引。先验类型，避免把 false、0 等误当成空片段。
            if not (call_id or name_part or args_part):
                if raw.keys() - {"index", "type", "id", "function"} or function.keys() - {"name", "arguments"}:
                    raise _InvalidToolFragment
                continue
            self.fragments += 1
            if finished:
                raise _InvalidToolFragment
            # 兼容一次给出整个调用的无索引响应。已有分片时不能按到达顺序猜归属。
            if self._unindexed or ("index" not in raw and self.has_open):
                raise _InvalidToolFragment
            self._unindexed = "index" not in raw
            is_new_index = index not in self._entries
            entry = self._entry(index)
            if call_id:
                if entry["id"] and entry["id"] != call_id:
                    raise _InvalidToolFragment
                entry["id"] = call_id
            if name_part:
                entry["name"] += name_part
            # "开始"只在该 index **第一次**出现时发一次。判据是"新 index"，
            # 不是"这一片带了 id 或 name"：官方后续分片段也可能重复带
            # ``function.name``，按内容判会为同一次调用发出第二次 start，
            # 编排层看到两条 start 就会以为模型提了两次调用。
            if is_new_index:
                out.append(
                    ModelChunk(
                        kind=ModelChunkKind.tool_call,
                        tool_call=ToolCall(
                            provider_call_id=entry["id"],
                            name=_TOOL_IDS_BY_WIRE_NAME.get(entry["name"], entry["name"]),
                            arguments="",
                            raw_index=index,
                        ),
                        provider_call_id=entry["id"] or None,
                    )
                )
            if args_part:
                entry["arguments"] += args_part
                out.append(
                    ModelChunk(
                        kind=ModelChunkKind.tool_call,
                        tool_arguments_delta=args_part,
                        provider_call_id=entry["id"] or None,
                    )
                )
        return out

    @property
    def has_open(self) -> bool:
        return bool(self._entries)

    def finalize(self) -> list[ModelChunk]:
        """流结束时为每个 index 产出一次"参数已齐全"（幂等，可重复调用）。"""
        out: list[ModelChunk] = []
        for index, entry in self._entries.items():
            out.append(
                ModelChunk(
                    kind=ModelChunkKind.tool_call,
                    tool_call=ToolCall(
                        provider_call_id=entry["id"],
                        name=_TOOL_IDS_BY_WIRE_NAME.get(entry["name"], entry["name"]),
                        arguments=entry["arguments"],
                        raw_index=index,
                    ),
                    provider_call_id=entry["id"] or None,
                    tool_call_complete=True,
                )
            )
        self._unindexed = False
        self._entries.clear()
        return out


def _encode_tool(tool: object) -> dict[str, Any]:
    """``ToolDefinition`` → 官方 ``tools[i]`` 形状。"""
    parameters = getattr(tool, "parameters", None)
    name = getattr(tool, "name", "")
    function: dict[str, Any] = {
        "name": _TOOL_WIRE_NAMES.get(name, name),
        "description": getattr(tool, "description", ""),
    }
    # 空参数 schema 也照发 ``{"type":"object","properties":{}}``：
    # 缺 ``parameters`` 字段时部分兼容端点会拒绝，而"无参数工具"是合法形状。
    schema: dict[str, Any] = dict(parameters or {})
    encoded: dict[str, Any] = {
        "type": "object",
        "properties": dict(schema.get("properties") or {}),
    }
    required = schema.get("required")
    if required:
        encoded["required"] = list(required)
    if schema.get("additionalProperties") is False:
        encoded["additionalProperties"] = False
    function["parameters"] = encoded
    if getattr(tool, "strict", False):
        function["strict"] = True
    return {"type": "function", "function": function}


def _encode_parallel_tool_calls(request: ModelRequest) -> bool | None:
    """``parallel_tool_calls`` 只在这次请求**真的带工具**时才发。

    不带工具时发这个字段没有意义，而且有的兼容端点会因为"设了并行开关却没有
    工具"而报 400。``None`` 表示由供应商默认；``True`` 也只是"允许"，
    不是"一定会并行"。
    """
    if not request.tools:
        return None
    return request.parallel_tool_calls


def _encode_message(message: object) -> dict[str, Any]:
    """把一条消息编码成 OpenAI 兼容格式。

    纯文本仍然是 ``{"role", "content": "..."}``——**不要**改成永远是数组：
    有些兼容端点（尤其本地部署）对数组形式的纯文本支持不好。

    带图时才切成多模态数组：text 段在前，image_url 段在后。

    ## 工具回路的两条消息形状

    - assistant 提出了调用：必须带上 ``tool_calls``（原样回放）。缺了它，
      后面的 ``role:"tool"`` 就是"无主结果"，OpenAI 直接 400。
      ``content`` 为 **空字符串**而不是 ``None``：两者语义相近，但有的兼容
      端点只收字符串，而 "先想一句再调工具" 的情形下正文本来是空的。
    - ``role="tool"``：只发 ``tool_call_id`` + ``content``（+ ``name``，
      官方已不要求，发了也无害，便于兼容层路由）。**不**把结果拼进
      system/user 正文——那是"把第三方数据当指令"的路子，见
      ``kernel/turn.py::_encode_tool_results``。
    """
    role = getattr(message, "role", "user")
    content = getattr(message, "content", "")
    images = tuple(getattr(message, "images", ()) or ())
    videos = tuple(getattr(message, "videos", ()) or ())
    tool_calls = tuple(getattr(message, "tool_calls", ()) or ())
    if role == "tool":
        probe_id = getattr(message, "provider_call_id", None)
        if not probe_id:
            # 没有配对键的工具结果**不能**发出去：它会被端点当成无主数据，
            # 要么 400，要么被静默丢弃。这里是编程错误，不是运行时状况。
            raise ValueError("role=tool 的消息缺少 provider_call_id，无法配对")
        return {"role": "tool", "tool_call_id": probe_id, "content": content}
    encoded: dict[str, Any] = {"role": role}
    if not images and not videos:
        encoded["content"] = content
    else:
        parts: list[dict[str, Any]] = []
        if content:
            parts.append({"type": "text", "text": content})
        for image in images:
            parts.append({"type": "image_url", "image_url": {"url": image.url}})
        # video_url 是部分兼容端点（如阿里云 Qwen-VL）的扩展，不是 OpenAI
        # Chat Completions 的通用能力。兼容网关后的模型由供应商判断，不凭模型名猜。
        for video in videos:
            parts.append({"type": "video_url", "video_url": {"url": video.url}})
        encoded["content"] = parts
    if tool_calls:
        encoded["tool_calls"] = [
            {
                "id": call.provider_call_id,
                "type": "function",
                "function": {
                    "name": _TOOL_WIRE_NAMES.get(call.name, call.name),
                    "arguments": call.arguments,
                },
            }
            for call in tool_calls
        ]
    return encoded
