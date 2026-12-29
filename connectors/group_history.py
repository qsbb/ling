"""Optional local platform authority. No claims from a message payload are trusted."""

from __future__ import annotations

import asyncio
import json
import os
import secrets
import stat
from pathlib import Path
from typing import Any

from ling.ports.channel import GroupHistoryAssertion, GroupHistoryOrigin


def _id(value: object) -> bool:
    return (isinstance(value, str) and 0 < len(value) <= 128 and value == value.strip()
            and value.isprintable())


async def _proof(connector: Any, ref: str, *, message_id: str | None = None) -> dict | None:
    path = os.getenv("LING_GROUP_HISTORY_SOCKET" if message_id is None else "LING_GROUP_EVENT_SOCKET")
    account = connector.configured_account_id
    namespace, sep, group = ref.partition(":group:")
    if (not path or not os.path.isabs(path) or not account or not sep
            or namespace != connector.instance_id or not _id(group) or ":" in group
            or getattr(connector, "login_account_mismatch", False)
            or getattr(connector, "_ling_runtime_active", True) is False):
        return None
    key = getattr(connector, "_ling_instance_key", (connector.connector_id, namespace))
    if not key or key[0] != connector.connector_id:
        return None
    challenge = dict(
        version="ling.group-visibility.v1", nonce=secrets.token_hex(24),
        channel=key[0], instance=key[1], account=account, group=group,
    )
    if message_id is not None:
        if not _id(message_id) or key[0] != "onebot":
            return None
        challenge.update(version="ling.group-event.v1", message_id=message_id)
    try:
        endpoint = Path(path)
        info = endpoint.lstat()
        parent = endpoint.parent.stat()
        if (not stat.S_ISSOCK(info.st_mode) or parent.st_mode & 0o022
                or any(item.st_uid not in {0, os.geteuid()} for item in (parent, info))):
            return None
        async with asyncio.timeout(0.45):
            reader, writer = await asyncio.open_unix_connection(path, limit=256 * 1024)
            try:
                writer.write(json.dumps(challenge).encode() + b"\n")
                await writer.drain()
                response = json.loads(await reader.readuntil(b"\n"))
            finally:
                writer.close()
        if (not isinstance(response, dict) or response.get("request") != challenge
                or connector.configured_account_id != account
                or getattr(connector, "_ling_instance_key", key) != key
                or connector.instance_id != namespace
                or getattr(connector, "login_account_mismatch", False)
                or getattr(connector, "_ling_runtime_active", True) is False):
            return None
        return response
    except (OSError, ValueError, asyncio.IncompleteReadError, asyncio.LimitOverrunError):
        return None


async def group_event(connector: Any, ref: str, message_id: str) -> str | None:
    """A matching key describes one event, not a right to read that event."""
    response = await _proof(connector, ref, message_id=message_id)
    if response and response.get("scope") == "same_group_all_receivers" and _id(response.get("event")):
        return str(response["event"])
    return None


async def whole_group_history(connector: Any, ref: str) -> frozenset[str] | GroupHistoryAssertion | None:
    """Ask the operator's trusted platform service for a fresh audience assertion."""
    response = await _proof(connector, ref)
    if not response or response.get("audience") != "all_current_members":
        return None
    ids = response.get("visible_message_ids")
    if not isinstance(ids, list) or len(ids) > 2000 or not all(_id(mid) for mid in ids):
        return None
    sources = response.get("visible_originals", [])
    if not isinstance(sources, list) or len(sources) + len(ids) > 2000:
        return None
    if not sources:
        return frozenset(ids)
    origins = set()
    for source in sources:
        if (not isinstance(source, dict) or source.get("group") != response["request"]["group"]
                or not all(_id(source.get(part)) for part in ("instance", "account", "message_id"))):
            return None
        origins.add(GroupHistoryOrigin(source["instance"], source["account"], source["group"], source["message_id"]))
    return GroupHistoryAssertion(frozenset(ids), frozenset(origins))
