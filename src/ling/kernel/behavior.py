"""行为模型的单次请求。调用方提供已经按场景和受众筛过的观察，不共享会话。"""

from __future__ import annotations

import asyncio
import json
import logging
import time
from collections.abc import Awaitable, Callable
from typing import TypedDict

from ling.contracts.model_output import unwrap_json_fence
from ling.models.behavior import BehaviorResponse as BehaviorResponse
from ling.models.behavior import parse_behavior_object as parse_behavior_object
from ling.models.router import ModelRouter, StreamOutcome
from ling.ports.config import EffectiveConfig
from ling.ports.model import ChatMessageIn, ImagePart, ModelError, ModelErrorKind, ModelTarget

logger = logging.getLogger(__name__)


def transient_model_error(kind: ModelErrorKind, retriable: bool) -> bool:
    """Only a temporary failure may reopen a local decision."""
    return retriable and kind in {ModelErrorKind.unavailable, ModelErrorKind.timeout, ModelErrorKind.error}


class _StreamChecks(TypedDict, total=False):
    pinned_target: ModelTarget
    recheck_authorization: Callable[[], Awaitable[None]]


async def request_behavior(
    router: ModelRouter, config: EffectiveConfig, *, prompt: str, observation: dict,
    profile: str = "life.action", timeout: float | None = None, limit: int | None = None, require_stop: bool = False,
    allow_fallback: bool = False, pinned_target: ModelTarget | None = None,
    recheck_authorization: Callable[[], Awaitable[None]] | None = None,
    images: tuple[ImagePart, ...] = (),
    on_failure: Callable[[str], None] | None = None,
    on_model_error: Callable[[ModelErrorKind, bool], None] | None = None,
    cancelled: Callable[[], bool] | None = None, observe: Callable[[StreamOutcome], None] | None = None,
) -> dict:
    """只收一个 JSON 对象。即时外部动作还必须有唯一的正常结束帧。"""
    # 可选 timeout 只给独立的动作有效期。生成的首帧与总等待由路由控制。
    started = time.monotonic()
    status = "invalid"
    checks: _StreamChecks = {}
    if pinned_target:
        checks["pinned_target"] = pinned_target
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
                if pinned_target and outcome.target != pinned_target:
                    return {}
                if observe:
                    observe(outcome)
                if cancelled and cancelled():
                    status = "cancelled"
                    return {}
                response.feed(chunk, outcome)
        if timeout is not None and time.monotonic() - started >= timeout:
            status = "timeout"
            return {}
        # A private reflection may arrive as a Markdown code block. Validate
        # stream completion first and keep action and tool protocols unchanged.
        if profile == "reflection":
            parsed = parse_behavior_object(unwrap_json_fence(response.text()))
        else:
            parsed = response.decision()
        status = "object"
        return parsed
    except TimeoutError:
        status = "timeout"
        return {}
    except ModelError as exc:
        status = "timeout" if exc.kind == ModelErrorKind.timeout else "error"
        if on_model_error:
            on_model_error(exc.kind, exc.retriable)
        return {}
    except (ValueError, RecursionError):
        return {}
    finally:
        if status != "object" and on_failure is not None:
            on_failure(status)
        logger.info("行为请求 status=%s elapsed_ms=%d", status, (time.monotonic() - started) * 1000)
