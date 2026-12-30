"""Bound and record a local HTTP exchange, never URLs, headers, bodies or exception text."""

from __future__ import annotations

import asyncio
import time
from collections.abc import AsyncIterator, Awaitable
from contextlib import AbstractAsyncContextManager, AsyncExitStack, asynccontextmanager

import httpx

from ling.ops.diagnostics import current, new_ref, record


def transport_code(exc: BaseException) -> str:
    if isinstance(exc, httpx.ConnectTimeout):
        return "connect_timeout"
    if isinstance(exc, httpx.ReadTimeout):
        return "read_timeout"
    if isinstance(exc, httpx.WriteTimeout):
        return "write_timeout"
    if isinstance(exc, httpx.PoolTimeout):
        return "pool_timeout"
    if isinstance(exc, (httpx.TimeoutException, TimeoutError)):
        return "timeout"
    if isinstance(exc, httpx.ConnectError):
        return "connect_error"
    if isinstance(exc, httpx.HTTPError):
        return "network_error"
    return "request_error"


async def observe_http(
    exchange: Awaitable[httpx.Response], domain: str, action: str, *,
    timeout: float, provider_id: str = "", model_id: str = "",
) -> httpx.Response:
    """One attempt at the HTTP client boundary. A response does not prove a business result."""
    started = time.monotonic()
    request_id = new_ref()
    context = current()
    call_id = context.get("call_id") or new_ref()

    def finish(outcome: str, code: str = "", status: int | None = None) -> None:
        record(
            domain, action, outcome, stage="http", code=code, request_id=request_id,
            duration_ms=int((time.monotonic() - started) * 1000), timeout_ms=timeout * 1000 if isinstance(timeout, (int, float)) else None,
            provider_id=context.get("provider_id") or provider_id, model_id=model_id, http_status=status,
            call_id=call_id, called=True,
        )

    try:
        # HTTPX bounds individual reads. A buffered response can keep arriving
        # indefinitely, so the complete exchange also needs a wall-clock limit.
        # For streams this scope covers headers only, see observe_stream below.
        async with asyncio.timeout(timeout):
            response = await exchange
    except TimeoutError as exc:
        finish("failed", "timeout")
        raise httpx.TimeoutException("model exchange timed out") from exc
    except asyncio.CancelledError:
        finish("cancelled", "cancelled")
        raise
    except Exception as exc:
        finish("failed", transport_code(exc))
        raise
    status = response.status_code
    if 200 <= status < 300:
        finish("succeeded", status=status)
    else:
        finish("failed", "http_error", status)
    return response


@asynccontextmanager
async def observe_stream(
    exchange: AbstractAsyncContextManager[httpx.Response], *,
    timeout: float, provider_id: str, model_id: str,
) -> AsyncIterator[httpx.Response]:
    # Scope ends at header arrival. Streaming and parse errors belong to the candidate.
    async with AsyncExitStack() as stack:
        response = await observe_http(
            stack.enter_async_context(exchange), "model", "request",
            timeout=timeout, provider_id=provider_id, model_id=model_id,
        )
        yield response
