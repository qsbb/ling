"""Apply the limits of one concrete model to a single request, never to stored history."""

from __future__ import annotations

import hashlib
import json
from collections.abc import Iterator
from dataclasses import replace
from typing import Any

from ling.ports.config import ProviderConfig
from ling.ports.model import (
    ChatMessageIn,
    ModelError,
    ModelErrorKind,
    ModelRequest,
    ProviderKind,
)

# No provider tokenizer, image dimensions or video duration is part of the port.
# Use a 32 × 32 patch grid per image and four such frames for a native video as
# planning estimates only. Counting base64 characters would price transport bytes.
_IMAGE_TOKENS = 32 * 32
_VIDEO_TOKENS = 4 * _IMAGE_TOKENS
_MESSAGE_OVERHEAD = 4


class ContextWindowExceeded(ModelError):
    """Mandatory input leaves no space for generation. The adapter was never called."""


def _text_tokens(text: str) -> int:
    # Roughly one token per CJK character or three ASCII bytes. Round up so
    # small IDs, short tool results and punctuation never disappear entirely.
    return (len(text.encode("utf-8")) + 2) // 3


def _json_tokens(value: object) -> int:
    return _text_tokens(json.dumps(value, ensure_ascii=False, separators=(",", ":")))


def _message_tokens(message: ChatMessageIn) -> int:
    cost = (
        _MESSAGE_OVERHEAD
        + _text_tokens(message.content)
        + len(message.images) * _IMAGE_TOKENS
        + len(message.videos) * _VIDEO_TOKENS
    )
    if message.provider_call_id:
        cost += _text_tokens(message.provider_call_id)
    for call in message.tool_calls:
        cost += _json_tokens({
            "id": call.provider_call_id, "name": call.name, "arguments": call.arguments,
        })
    # Native adapters replay one opaque context per batch, even for parallel calls.
    replay = next((c.provider_replay for c in message.tool_calls if c.provider_replay), None)
    if replay is not None:
        cost += _json_tokens(replay.items)
    return cost


def _tool_tokens(request: ModelRequest) -> int:
    if not request.tools:
        return 0
    return _json_tokens({
        "tools": [
            {"type": "function", "function": {
                "name": tool.name, "description": tool.description,
                "parameters": {"properties": {}, **tool.parameters, "type": "object"},
                "strict": tool.strict,
            }}
            for tool in request.tools
        ],
        "tool_choice": request.tool_choice,
        "parallel_tool_calls": request.parallel_tool_calls,
    })


def _turn_starts(messages: list[ChatMessageIn]) -> Iterator[int]:
    """A quote, question, media and follow-up instruction may all be user messages."""
    awaiting_input = True
    for i, message in enumerate(messages):
        if message.tool_calls or message.is_tool_result():
            # The active tool loop and all appended input belong to the same turn.
            break
        if message.role == "assistant":
            awaiting_input = True
        elif message.role == "user" and awaiting_input:
            yield i
            awaiting_input = False


def _system_cuts(messages: list[ChatMessageIn]) -> Iterator[tuple[int, ChatMessageIn | None, int]]:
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
        yield i, block, sum(s.priority == priority for s in layout.sections)


def limit_request(
    request: ModelRequest, provider: ProviderConfig, *, evidence: dict[str, Any] | None = None,
) -> ModelRequest:
    """Combine the operation, provider and selected model caps at the send boundary."""
    model = next((m for m in provider.models if m.model_id == request.model_id), None)
    window = model.context_window_tokens if model else None
    caps = (request.max_tokens, provider.max_output_effective(), model.max_output_tokens if model else None)
    output = min((n for n in caps if n is not None), default=None)
    if window is None:
        # Unlisted IDs from older revisions and models without a configured
        # window keep their original messages and the adapter's default if unset.
        return replace(request, max_tokens=output)

    if output is None and provider.kind == ProviderKind.anthropic:
        from ling.models.anthropic import DEFAULT_MAX_TOKENS

        output = DEFAULT_MAX_TOKENS

    messages = request.messages
    costs = [_message_tokens(message) for message in messages]
    size = _MESSAGE_OVERHEAD + _tool_tokens(request) + sum(costs)
    # Reserve a feasible configured output first. An absent or oversized
    # inherited ceiling must not evict the entire conversation. In that case
    # reserve a quarter of the window for generation, allowing all free space
    # after fitting history. This is a packing preference, not an output cap.
    reserve = output if output is not None and output < window else max(1, window // 4)
    changed: dict[int, ChatMessageIn | None] = {}
    dropped_sections = 0
    if size + reserve > window:
        for i, block, count in _system_cuts(messages):
            cost = _message_tokens(block) if block else 0
            size += cost - costs[i]
            costs[i] = cost
            dropped_sections += count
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
            dropped_history_messages=dropped_history, dropped_system_sections=dropped_sections,
        )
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
