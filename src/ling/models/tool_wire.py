"""Evidence about the *encoded* request, never prompts, arguments, results or credentials."""

from __future__ import annotations

import hashlib
import json
import re
from collections import OrderedDict
from collections.abc import Iterator
from contextlib import contextmanager
from contextvars import ContextVar
from datetime import UTC, datetime
from typing import Any

import httpx

from ling.ports.model import ModelError, ModelErrorKind, ModelRequest

_current: ContextVar[list[dict[str, Any]] | None] = ContextVar("ling_tool_wire", default=None)
_latest: OrderedDict[tuple[str, str, int, str], dict[str, Any]] = OrderedDict()


@contextmanager
def collect_wire() -> Iterator[list[dict[str, Any]]]:
    entries: list[dict[str, Any]] = []
    token = _current.set(entries)
    try:
        yield entries
    finally:
        _current.reset(token)


def latest_wire(
    provider_id: str, model_id: str, revision: int, profile: str
) -> dict[str, Any] | None:
    value = _latest.get((provider_id, model_id, revision, profile))
    return None if value is None else dict(value)


def wire_attempt(
    provider: str, request: ModelRequest, body: dict[str, Any], *, endpoint: str = ""
) -> dict[str, Any]:
    defs = body.get("tools", [])
    names = [str(item.get("function", item).get("name", "")) for item in defs]
    item = dict(
        provider=provider,
        model=request.model_id,
        profile=request.profile,
        endpoint_fingerprint=hashlib.sha256(endpoint.encode()).hexdigest()[:20],
        schema_version=1,
        revision=request.config_revision,
        tool_count=len(names),
        names=names,
        schema_sha256=hashlib.sha256(
            json.dumps(defs, ensure_ascii=False, sort_keys=True, separators=(",", ":")).encode()
        ).hexdigest(),
        state="attempted",
        model_selection="unknown",
        at=datetime.now(UTC).isoformat(),
    )
    rows = _current.get()
    if rows is not None:
        rows.append(item)
    return item


def wire_state(row: dict[str, Any], state: str, status: int | None = None) -> None:
    row["state"] = state
    if status is not None:
        row["http_status"] = status
    if not row["tool_count"]:
        return
    key = (row["provider"], row["model"], row["revision"], row["profile"])
    _latest[key] = {
        k: row[k]
        for k in (
            "provider",
            "model",
            "state",
            "at",
            "tool_count",
            "endpoint_fingerprint",
            "schema_sha256",
            "revision",
            "profile",
            "model_selection",
        )
    }
    _latest.move_to_end(key)
    if len(_latest) > 512:
        _latest.popitem(last=False)


def wire_finished(row: dict, selected: bool) -> None:
    row["model_selection"] = "selected" if selected else "not_selected"
    wire_state(row, "response")


def explicit_tool_error(error: object) -> bool:
    """Never extrapolate from an HTTP status, malformed schema, text output, or another option."""
    if not isinstance(error, dict):
        return False
    code = error.get("code")
    if code in (
        "tools_not_supported",
        "tool_calling_not_supported",
        "model_does_not_support_tools",
    ):
        return True
    if error.get("param") == "tools" and code in ("unsupported_parameter", "not_supported"):
        return True
    text = str(error.get("message", ""))[:1000].strip().lower()
    return bool(
        re.fullmatch(
            r"(?:this |the |selected )?(?:model|endpoint)(?: [a-z0-9._/-]+)? (?:does not|doesn't) support "
            r"(?:tools|tool calling|function calling)[.!]?"
            r"|(?:tools|tool calling|function calling) (?:is|are) not supported (?:by|for|on) "
            r"(?:this |the )?(?:model|endpoint)(?:[ :]+[a-z0-9._/-]+)?[.!]?",
            text,
        )
    )


async def safe_error_object(response: httpx.Response) -> object:
    # Bounded even for an untrusted compatible gateway. Never echo arbitrary error text.
    async for raw in response.aiter_bytes(chunk_size=8192):
        try:
            parsed = json.loads(raw)
        except (ValueError, UnicodeError):
            break
        return parsed.get("error") if isinstance(parsed, dict) else None
    return None


class ToolStreamError(ModelError):
    """A tool proposal ended outside the tool protocol. It must never be replayed."""

    def __init__(self, wire: dict[str, Any], finish: object, fragments: int) -> None:
        reason = finish if finish in ("stop", "length", "content_filter", "tool_calls") else (
            "eof" if finish is None else "other"
        )
        wire.update(finish_reason=reason, tool_fragments=fragments)
        wire_state(wire, "stream_error")
        detail = "工具流在调用完成前断开" if finish is None else "工具调用未正常闭合"
        super().__init__(ModelErrorKind.error, detail, retriable=False, diagnostic_code="tool_stream_invalid")
        self.finish_reason = reason
        self.fragments = fragments


class ToolEndpointRejected(ModelError):
    def __init__(self, status: int | None = None) -> None:
        super().__init__(
            ModelErrorKind.unsupported,
            "该模型端点明确拒绝本次工具调用能力",
            retriable=False,
            http_status=status,
        )


class ToolOptionRejected(ModelError):
    def __init__(self, parameter: str, status: int) -> None:
        self.parameter = parameter
        super().__init__(
            ModelErrorKind.error,
            "端点不接受工具请求选项：" + parameter,
            retriable=False,
            http_status=status,
        )


def check_tools_error(row, request, error, status: int) -> None:
    if not request.tools or status not in {400, 404, 415, 422} or not isinstance(error, dict):
        return
    if explicit_tool_error(error):
        wire_state(row, "upstream_rejected", status)
        raise ToolEndpointRejected(status)
    param, code = str(error.get("param", "")), str(error.get("code", ""))
    if code in {"unsupported_parameter", "not_supported", "unknown_parameter"} and (
        param == "parallel_tool_calls"
        and request.parallel_tool_calls is not None
        or param == "tool_choice"
        and request.tool_choice == "auto"
    ):
        wire_state(row, "option_rejected", status)
        raise ToolOptionRejected(param, status)
    if code in {"too_many_tools", "tool_catalog_limit", "max_tools_exceeded"}:
        wire_state(row, "tool_catalog_limit", status)
        raise ModelError(
            ModelErrorKind.error,
            "tool_catalog_limit：端点工具数量上限；未裁剪授权集合",
            retriable=False,
            http_status=status,
        )
    if code in {"invalid_schema", "invalid_function_parameters", "invalid_tool_schema"}:
        wire_state(row, "invalid_tool_schema", status)
