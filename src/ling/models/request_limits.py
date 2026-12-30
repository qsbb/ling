"""Apply the limits of one concrete model to a single request, never to stored history."""

from __future__ import annotations

import hashlib
import json
from collections.abc import Iterator, Sequence
from dataclasses import replace
from typing import Any

from ling.ports.config import EffectiveConfig, ProviderConfig
from ling.ports.model import (
    ChatMessageIn,
    ModelError,
    ModelErrorKind,
    ModelRequest,
    ModelTarget,
    ProviderKind,
    ToolDefinition,
    media_request_error,
)

# No provider tokenizer, image dimensions or video duration is part of the port.
# Use a 32 × 32 patch grid per image and four such frames for a native video as
# planning estimates only. Counting base64 characters would price transport bytes.
_IMAGE_TOKENS = 32 * 32
_VIDEO_TOKENS = 4 * _IMAGE_TOKENS
_MESSAGE_OVERHEAD = 4


class ContextWindowExceeded(ModelError):
    """Mandatory input leaves no space for generation. The adapter was never called."""


class InputTooLarge(ModelError):
    """The provider rejected this request's size. Other requests may still fit."""


def check_input_size(request: ModelRequest, status: int | None, error: object) -> None:
    if status == 413 and request.has_media:
        raise media_request_error(status)
    code = (error.get("code") or error.get("type")) if isinstance(error, dict) else None
    if status == 413 or (
        status in (400, 422, None) and code in ("context_length_exceeded", "request_too_large")
    ):
        raise InputTooLarge(
            ModelErrorKind.unsupported, "这次请求超过模型或服务的输入上限，请缩短内容或调整模型窗口。",
            retriable=False, http_status=status, diagnostic_code="context_window_exceeded",
        )


def estimate_text_tokens(text: str) -> int:
    # Roughly one token per CJK character or three ASCII bytes. Round up so
    # small IDs, short tool results and punctuation never disappear entirely.
    return (len(text.encode("utf-8")) + 2) // 3


def _json_tokens(value: object) -> int:
    return estimate_text_tokens(json.dumps(value, ensure_ascii=False, separators=(",", ":")))


def _message_tokens(message: ChatMessageIn) -> int:
    # Estimate the same merged batch the adapter sends. The accepted calls
    # replace their replay placeholders, including in multi-call responses.
    replay = next((c.provider_replay for c in message.tool_calls if c.provider_replay), None)
    if replay and replay.kind == ProviderKind.chat_responses:
        from ling.models.chat_responses import _encode_call_batch as responses_batch

        return _MESSAGE_OVERHEAD + _json_tokens(responses_batch(message, replay))
    if replay and replay.kind == ProviderKind.anthropic:
        from ling.models.anthropic import _encode_call_batch as anthropic_batch

        return _MESSAGE_OVERHEAD + _json_tokens(anthropic_batch(message, replay))
    cost = (
        _MESSAGE_OVERHEAD
        + estimate_text_tokens(message.content)
        + len(message.images) * _IMAGE_TOKENS
        + len(message.videos) * _VIDEO_TOKENS
    )
    if message.provider_call_id:
        cost += estimate_text_tokens(message.provider_call_id)
    for call in message.tool_calls:
        cost += _json_tokens({
            "id": call.provider_call_id, "name": call.name, "arguments": call.arguments,
        })
    if replay is not None:
        cost += _json_tokens(replay.items)
    return cost


def _tool_payload(tool: ToolDefinition) -> dict[str, Any]:
    return {"type": "function", "function": {
        "name": tool.name, "description": tool.description,
        "parameters": {"properties": {}, **tool.parameters, "type": "object"},
        "strict": tool.strict,
    }}


def definition_tokens(tool: ToolDefinition) -> int:
    return _json_tokens(_tool_payload(tool)) + 1  # Include the list separator.


def tool_tokens(
    tools: Sequence[ToolDefinition], choice: str | None = "auto", parallel: bool | None = None,
) -> int:
    if not tools:
        return 0
    return _json_tokens({
        "tools": [_tool_payload(tool) for tool in tools],
        "tool_choice": choice,
        "parallel_tool_calls": parallel,
    })


def _tool_tokens(request: ModelRequest) -> int:
    return tool_tokens(request.tools, request.tool_choice, request.parallel_tool_calls)


def _output_limits(
    provider: ProviderConfig, model_id: str, requested: int | None = None,
) -> tuple[int | None, int | None, int]:
    model = next((m for m in provider.models if m.model_id == model_id), None)
    window = model.context_window_tokens if model else None
    caps = (requested, provider.max_output_effective(), model.max_output_tokens if model else None)
    output = min((n for n in caps if n is not None), default=None)
    if window is None:
        return None, output, 0
    if output is None and provider.kind == ProviderKind.anthropic:
        from ling.models.anthropic import DEFAULT_MAX_TOKENS

        output = DEFAULT_MAX_TOKENS
    reserve = output if output is not None and output < window else max(1, window // 4)
    return window, output, reserve


def input_capacity(provider: ProviderConfig, model_id: str) -> tuple[int | None, int | None]:
    """预留生成空间后的建议输入量与整个窗口。未知时由供应商决定。"""
    window, _, reserve = _output_limits(provider, model_id)
    return (window - reserve, window) if window is not None else (None, None)


def estimate_input_tokens(messages: Sequence[ChatMessageIn]) -> int:
    """与发送时一致的纯消息费用，不含工具声明。"""
    return _MESSAGE_OVERHEAD + sum(map(_message_tokens, messages))


def json_headroom(
    config: EffectiveConfig, profile: str, prompt: str, data: dict, *,
    target: ModelTarget | None = None, tools: Sequence[ToolDefinition] = (), compact: bool = False,
) -> int | None:
    """Remaining input for a system message and one JSON observation. Negative means over budget."""
    binding = target or config.resolve_profile(profile)
    provider = config.providers.get(binding.provider_id or "")
    if not provider or not binding.model_id:
        return None
    available, _ = input_capacity(provider, binding.model_id)
    if available is None:
        return None
    payload = json.dumps(data, ensure_ascii=False, separators=(",", ":") if compact else None)
    messages = (ChatMessageIn("system", prompt), ChatMessageIn("user", payload))
    return available - estimate_input_tokens(messages) - tool_tokens(tools, parallel=False)


def fit_json_items(
    config: EffectiveConfig, profile: str, prompt: str, data: dict, *,
    key: str, required: frozenset[str], target: ModelTarget | None = None,
    tools: Sequence[ToolDefinition] = (), compact: bool = False,
) -> dict:
    """Fit a ranked list of complete, aliased facts. Keep the surrounding packet and required items."""
    items = data[key]
    if not items:
        return data
    full = json_headroom(config, profile, prompt, data, target=target, tools=tools, compact=compact)
    if full is None or full >= 0:
        return data
    base = {**data, key: [item for item in items if item["id"] in required]}
    remaining = json_headroom(config, profile, prompt, base, target=target, tools=tools, compact=compact)
    if remaining is None or remaining <= 0:
        return base
    selected = set(required)
    for item in items:
        if item["id"] in required:
            continue
        text = json.dumps(item, ensure_ascii=False, separators=(",", ":") if compact else None)
        separator = ("," if compact else ", ") if selected else ""
        size = estimate_text_tokens(separator + text)
        if size <= remaining:
            selected.add(item["id"])
            remaining -= size
    return {**data, key: [item for item in items if item["id"] in selected]}


def tool_headroom(
    provider: ProviderConfig, model_id: str, messages: Sequence[ChatMessageIn],
) -> int | None:
    """Definition budget before sacrificing any history. The send boundary still has final say."""
    available, _ = input_capacity(provider, model_id)
    return None if available is None else max(0, available - estimate_input_tokens(messages))


def _turn_starts(messages: list[ChatMessageIn]) -> Iterator[int]:
    """A quote, question, media and follow-up instruction may all be user messages."""
    awaiting_input = True
    previous_history = None
    for i, message in enumerate(messages):
        if message.tool_calls or message.is_tool_result():
            # The active tool loop and all appended input belong to the same turn.
            break
        if message.history_turn is not None:
            if message.role == "user" and (not message.history_turn or previous_history != message.history_turn):
                yield i
            previous_history = message.history_turn
            # The next untagged user block can include a quote, media, or the
            # actual question. Never split that block to keep older history.
            awaiting_input = True
            continue
        if message.role == "assistant":
            awaiting_input = True
        elif message.role == "user" and awaiting_input:
            yield i
            awaiting_input = False


def _system_cuts(messages: list[ChatMessageIn]) -> Iterator[tuple[int, ChatMessageIn | None, list[str]]]:
    """Yield progressively smaller blocks, using only the compiler's explicit boundaries."""
    cuts: set[tuple[int, int]] = set()
    for i, message in enumerate(messages):
        layout = message.system_layout
        if message.role != "system" or not layout or message.images or message.videos or message.tool_calls:
            continue
        # A later pass can e.g. hide links. Never reapply old offsets to edited text.
        if hashlib.sha256(message.content.encode("utf-8")).hexdigest() != layout.content_sha256:
            continue
        cuts.update((s.priority, i) for s in layout.sections if s.priority is not None)
    for priority, i in sorted(cuts):
        message = messages[i]
        layout = message.system_layout
        assert layout is not None
        kept = [
            message.content[s.start:s.end] for s in layout.sections
            if s.priority is None or s.priority > priority
        ]
        block = replace(message, content="\n\n".join(kept), system_layout=None) if kept else None
        yield i, block, [s.lane for s in layout.sections if s.priority == priority]


def required_input_tokens(messages: Sequence[ChatMessageIn]) -> int:
    """Cost after optional recall and old turns yield to the current input."""
    required = [m for m in messages if m.history_turn is None]
    cuts = {i: block for i, block, _ in _system_cuts(required)}
    return estimate_input_tokens([
        kept for i, item in enumerate(required) if (kept := cuts.get(i, item)) is not None
    ])


def limit_request(
    request: ModelRequest, provider: ProviderConfig, *, evidence: dict[str, Any] | None = None,
) -> ModelRequest:
    """Combine the operation, provider and selected model caps at the send boundary."""
    window, output, reserve = _output_limits(provider, request.model_id, request.max_tokens)
    if window is None:
        # Unlisted IDs from older revisions and models without a configured
        # window keep their original messages and the adapter's default if unset.
        return replace(request, max_tokens=output)

    messages = request.messages
    costs = [_message_tokens(message) for message in messages]
    size = _MESSAGE_OVERHEAD + _tool_tokens(request) + sum(costs)
    # Reserve a feasible configured output first. An absent or oversized
    # inherited ceiling must not evict the entire conversation. In that case
    # reserve a quarter of the window for generation, allowing all free space
    # after fitting history. This is a packing preference, not an output cap.
    changed: dict[int, ChatMessageIn | None] = {}
    dropped: list[str] = []
    if size + reserve > window:
        for i, block, lanes in _system_cuts(messages):
            cost = _message_tokens(block) if block else 0
            size += cost - costs[i]
            costs[i] = cost
            dropped.extend(lanes)
            changed[i] = block
            if size + reserve <= window:
                break
    dropped_history = 0
    if size + reserve > window:
        start = 0
        for stop in _turn_starts(messages):
            if size + reserve <= window:
                break
            # Evict complete turns only when we know another one follows.
            for i in range(start, stop):
                if messages[i].role != "system":
                    size -= costs[i]
                    changed[i] = None
                    dropped_history += 1
            start = stop

    if evidence is not None:
        evidence.update(
            context_window_tokens=window, estimated_input_tokens=size,
            dropped_history_messages=dropped_history, dropped_system_sections=len(dropped),
        )
        if dropped:
            evidence["dropped_lanes"] = sorted(set(filter(None, dropped)))
    remaining = window - size
    if remaining <= 0:
        raise ContextWindowExceeded(
            ModelErrorKind.unsupported,
            f"上下文窗口不足，必要输入估计需要 {size} tokens，窗口共 {window} tokens，"
            "无法预留输出。请缩短输入或检查模型窗口设置。",
            retriable=False,
        )
    output = min(remaining, output) if output is not None else remaining
    if evidence is not None:
        evidence["max_output_tokens"] = output
    if changed:
        messages = [
            kept for i, message in enumerate(messages)
            if (kept := changed.get(i, message)) is not None
        ]
    return replace(request, messages=messages, max_tokens=output)
