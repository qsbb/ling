"""行为模型的单次请求。调用方提供已经按场景和受众筛过的观察，不共享会话。"""

from __future__ import annotations

import asyncio
import json
import logging
import time
from collections.abc import Awaitable, Callable
from typing import Never, TypedDict

from ling.models.router import ModelRouter, StreamOutcome
from ling.ports.config import EffectiveConfig
from ling.ports.model import ChatMessageIn, ImagePart, ModelChunk, ModelChunkKind, ModelError

logger = logging.getLogger(__name__)


class _StreamChecks(TypedDict, total=False):
    recheck_authorization: Callable[[], Awaitable[None]]


def _unique_fields(pairs: list[tuple[str, object]]) -> dict:
    result: dict[str, object] = {}
    for key, value in pairs:
        if key in result:
            raise ValueError("duplicate field")
        result[key] = value
    return result


def _reject_constant(value: str) -> Never:
    raise ValueError("invalid JSON number")


def parse_behavior_object(text: str) -> dict:
    """行为文本和原生动作参数都只允许一个无歧义的 JSON 对象。"""
    value = json.loads(text, object_pairs_hook=_unique_fields, parse_constant=_reject_constant)
    if not isinstance(value, dict):
        raise ValueError("expected one JSON object")
    return value


class BehaviorResponse:
    """一份决定只能来自同一次输出。是否允许备用与是否需要确认结束分别判断。"""

    def __init__(
        self, *, allow_fallback: bool, require_stop: bool = True, native_tools: bool = False, limit: int = 4096,
    ) -> None:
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
        if not isinstance(chunk.delta, str) or len(self._text) + len(chunk.delta) > self._limit:
            raise ValueError("invalid behavior text")
        self._text += chunk.delta
        if self._proposed and (not self._native_tools or self._text.strip()):
            raise ValueError("unexpected or ambiguous tool proposal")
        if self._require_stop:
            if self.finish is not None or (not chunk.done and chunk.finish_reason is not None):
                raise ValueError("unexpected finish")
            if chunk.done:
                accepted = ("tool_calls",) if self._proposed else ("stop", "end_turn")
                if chunk.finish_reason not in accepted:
                    raise ValueError("incomplete decision")
                self.finish = chunk.finish_reason
        return tool

    def decision(self) -> dict:
        if self._proposed or (self._require_stop and self.finish is None):
            raise ValueError("missing text decision")
        return parse_behavior_object(self._text)


async def request_behavior(
    router: ModelRouter, config: EffectiveConfig, *, prompt: str, observation: dict,
    profile: str = "life.action", timeout: float = 20, limit: int = 4096, require_stop: bool = False,
    allow_fallback: bool = False,
    recheck_authorization: Callable[[], Awaitable[None]] | None = None,
    images: tuple[ImagePart, ...] = (),
    on_failure: Callable[[str], None] | None = None,
    cancelled: Callable[[], bool] | None = None, observe: Callable[[StreamOutcome], None] | None = None,
) -> dict:
    """只收一个 JSON 对象。即时外部动作还必须有唯一的正常结束帧。"""
    started = time.monotonic()
    status = "invalid"
    checks: _StreamChecks = {}
    if recheck_authorization:
        checks["recheck_authorization"] = recheck_authorization
    try:
        response = BehaviorResponse(allow_fallback=allow_fallback, require_stop=require_stop, limit=limit)
        async with asyncio.timeout(timeout):
            async for chunk, outcome in router.stream(
                config, profile=profile,
                allow_fallback=allow_fallback,
                **checks,
                messages=[
                    ChatMessageIn(role="system", content=prompt),
                    ChatMessageIn(role="user", content=json.dumps(observation, ensure_ascii=False), images=images),
                ],
            ):
                if observe:
                    observe(outcome)
                if cancelled and cancelled():
                    status = "cancelled"
                    return {}
                response.feed(chunk, outcome)
        if time.monotonic() - started >= timeout:
            status = "timeout"
            return {}
        parsed = response.decision()
        status = "object"
        return parsed
    except TimeoutError:
        status = "timeout"
        return {}
    except ModelError:
        status = "error"
        return {}
    except (ValueError, RecursionError):
        return {}
    finally:
        if status != "object" and on_failure is not None:
            on_failure(status)
        logger.info("行为请求 status=%s elapsed_ms=%d", status, (time.monotonic() - started) * 1000)
