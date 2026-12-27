"""Guarded transport for catalogue-only calls. Never accepts a URL or a new method."""

from __future__ import annotations

from contextvars import ContextVar
from typing import Any

bounded_business: ContextVar[bool] = ContextVar("onebot_bound_business", default=False)


async def invoke(connector: Any, action: str, params: dict[str, Any]) -> Any:
    from ling.capabilities import qq_snowluma
    from ling.capabilities.qq_catalog import lock
    from ling.capabilities.qq_params import NON_BUSINESS

    record = lock()["actions"].get(action)
    exclusive = (
        getattr(connector, "_qq_observed_version", None) == qq_snowluma.VERSION
        and action in qq_snowluma.EXCLUSIVE
        and action in qq_snowluma.ACTIONS
    )
    if not exclusive and (
        not record
        or record.get("upstream_stub")
        or (record["kind"] in NON_BUSINESS and action not in {"get_version_info", "get_login_info"})
    ):
        raise ValueError("not_a_business_method")
    token = bounded_business.set(True)
    try:
        return await connector._call(action, params)
    finally:
        bounded_business.reset(token)


def decode_download_stream(raw: bytes, *, expected_echo: str | None = None) -> dict[str, Any]:
    """NapCat and SnowLuma HTTP use blank-line delimited JSON envelopes with one final file_complete.

    Return a digest, not raw bytes, a signed CDN URL or path. A partial chunk is not a read.
    """
    import base64
    import binascii
    import hashlib
    import json

    from ling.ports.channel import ChannelError, ChannelErrorKind

    def bad():
        return ChannelError(ChannelErrorKind.uncertain, "平台文件流不完整或无法对应同一文件")

    parts = raw.strip().splitlines()
    frames = [p for p in parts if p.strip()]
    if not 2 <= len(frames) <= 260:
        raise bad()
    h = hashlib.sha256()
    size = 0
    first_name = None
    expected = None
    idx = 0
    echo = None
    for i, line in enumerate(frames):
        try:
            frame = json.loads(line)
        except (ValueError, UnicodeError):
            raise bad() from None
        if (
            not isinstance(frame, dict)
            or frame.get("status") != "ok"
            or type(frame.get("retcode")) is not int
            or frame["retcode"] != 0
            or frame.get("stream") != "stream-action"
            or not isinstance(frame.get("data"), dict)
        ):
            raise bad()
        if i == 0:
            echo = frame.get("echo")
        if (
            not isinstance(echo, str)
            or frame.get("echo") != echo
            or (expected_echo is not None and echo != expected_echo)
        ):
            raise bad()
        d = frame["data"]
        if "type" in d and d["type"] != ("response" if i == len(frames) - 1 else "stream"):
            raise bad()
        if i == 0:
            if d.get("data_type") != "file_info":
                raise bad()
            first_name = d.get("file_name")
            expected = d.get("file_size")
            if type(expected) is not int or not 0 <= expected <= 1024 * 1024:
                raise bad()
        elif i == len(frames) - 1:
            if (
                d.get("data_type") != "file_complete"
                or type(d.get("total_chunks")) is not int
                or d["total_chunks"] != idx
                or type(d.get("total_bytes")) is not int
                or d["total_bytes"] != size
                or ("file_name" in d and d["file_name"] != first_name)
                or size != expected
            ):
                raise bad()
        else:
            if (
                d.get("data_type") != "file_chunk"
                or type(d.get("index")) is not int
                or d["index"] != idx
            ):
                raise bad()
            try:
                block = base64.b64decode(d["data"], validate=True)
            except (KeyError, ValueError, TypeError, binascii.Error):
                raise bad() from None
            if (
                type(d.get("size")) is not int
                or d["size"] != len(block)
                or expected is None
                or size + len(block) > expected
            ):
                raise bad()
            idx += 1
            size += len(block)
            h.update(block)
    return {"content_sha256": h.hexdigest(), "file_size": size}


def qfile_code(url: Any) -> str | None:
    """Only canonical QQ Flash Transfer public shares, never a download URL."""
    import re

    m = (
        re.fullmatch(r"https://qfile\.qq\.com/q/([A-Za-z0-9_-]{1,256})/?", url)
        if isinstance(url, str)
        else None
    )
    return m.group(1) if m else None


async def resolve_fileset(connector: Any, url: str) -> str | None:
    """Internal, fixed-method locator. This service action is not callable as a tool."""
    from ling.capabilities import qq_snowluma
    from ling.capabilities.qq_params import VERSIONS

    version = getattr(connector, "_qq_observed_version", None)
    code = qfile_code(url)
    if not code or version not in (*VERSIONS, "4.18.41-unattested", qq_snowluma.VERSION):
        return None
    token = bounded_business.set(True)
    try:
        data = await connector._call("get_fileset_id", {"share_code": code})
    finally:
        bounded_business.reset(token)
    if not isinstance(data, dict) or not isinstance(data.get("fileset_id"), str):
        return None
    return data["fileset_id"]
