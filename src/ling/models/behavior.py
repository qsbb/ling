"""Validate one model response before a domain interprets a decision."""

from __future__ import annotations

from typing import TYPE_CHECKING

from ling.contracts.model_output import parse_model_json
from ling.ports.model import ModelChunk, ModelChunkKind

if TYPE_CHECKING:
    from ling.models.router import StreamOutcome


def parse_behavior_object(text: str) -> dict:
    """行为文本和原生动作参数都只允许一个无歧义的 JSON 对象。"""
    value = parse_model_json(text)
    if not isinstance(value, dict):
        raise ValueError("expected one JSON object")
    return value


class BehaviorResponse:
    """一份决定只能来自同一次输出。是否允许备用与是否需要确认结束分别判断。"""

    def __init__(
        self, *, allow_fallback: bool, require_stop: bool = True, native_tools: bool = False,
        limit: int | None = 4096, accept_bare_done: bool = False,
    ) -> None:
        self._accept_bare_done = accept_bare_done
        self._allow_fallback = allow_fallback
        self._require_stop = require_stop
        self._native_tools = native_tools
        self._limit = limit
        self._fallback: bool | None = None
        self._text = ""
        self._proposed = False
        self.finish: str | None = None

    def feed(self, chunk: ModelChunk, outcome: StreamOutcome) -> bool:
        """返回是否有需要调用方核验的工具片段。无效响应不得继续拼接。"""
        if outcome.error is not None or (outcome.fallback_used and not self._allow_fallback):
            raise ValueError("unusable model response")
        tool = chunk.is_tool_event() or chunk.kind == ModelChunkKind.tool_call or chunk.provider_call_id is not None
        self._proposed |= tool or outcome.tool_call_proposed
        if self._fallback is not None and self._fallback != outcome.fallback_used:
            raise ValueError("mixed model responses")
        if chunk.delta or self._proposed or chunk.done:
            self._fallback = outcome.fallback_used
        if not isinstance(chunk.delta, str) or (
            self._limit is not None and len(self._text) + len(chunk.delta) > self._limit
        ):
            raise ValueError("invalid behavior text")
        self._text += chunk.delta
        if self._proposed and (not self._native_tools or self._text.strip()):
            raise ValueError("unexpected or ambiguous tool proposal")
        if self._require_stop:
            if self.finish is not None or (not chunk.done and chunk.finish_reason is not None):
                raise ValueError("unexpected finish")
            if chunk.done:
                accepted = ("tool_calls",) if self._proposed else ("stop", "end_turn")
                if self._accept_bare_done and not self._proposed and chunk.finish_reason is None:
                    # Older text providers emit an explicit done frame without a reason.
                    self.finish = "done"
                    return tool
                if chunk.finish_reason not in accepted:
                    raise ValueError("incomplete decision")
                self.finish = chunk.finish_reason
        return tool

    def text(self) -> str:
        if self._proposed or (self._require_stop and self.finish is None):
            raise ValueError("missing text decision")
        return self._text

    def decision(self) -> dict:
        return parse_behavior_object(self.text())
