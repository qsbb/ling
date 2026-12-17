"""行为模型的单次请求。调用方提供已经按场景和受众筛过的观察，不共享会话。"""

from __future__ import annotations

import asyncio
import json
import logging
import time
from collections.abc import Awaitable, Callable
from typing import TypedDict

from ling.models.router import ModelRouter, StreamOutcome
from ling.ports.config import EffectiveConfig
from ling.ports.model import ChatMessageIn, ImagePart, ModelChunkKind, ModelError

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
        text = ""
        done = False
        async with asyncio.timeout(timeout):
            async for chunk, outcome in router.stream(
                config, profile=profile,
                allow_fallback=allow_fallback and not require_stop,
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
                if (outcome.error is not None or chunk.is_tool_event()
                        or chunk.kind == ModelChunkKind.tool_call or chunk.provider_call_id is not None):
                    return {}
                if require_stop:
                    if done or outcome.tool_call_proposed or outcome.fallback_used:
                        return {}
                    if chunk.done:
                        if chunk.finish_reason not in {"stop", "end_turn"}:
                            return {}
                        done = True
                    elif chunk.finish_reason is not None:
                        return {}
                text += chunk.delta or ""
                if len(text) > limit:
                    return {}
        if require_stop and not done:
            return {}
        if time.monotonic() - started >= timeout:
            status = "timeout"
            return {}
        parsed = json.loads(text, object_pairs_hook=_unique_fields)
        if not isinstance(parsed, dict):
            return {}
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
