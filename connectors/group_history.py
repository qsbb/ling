"""Optional local platform bridge. Never take visibility claims from chat events."""

from __future__ import annotations

import asyncio
import json
import os
import secrets
import stat
from pathlib import Path
from typing import Any


async def whole_group_history(connector: Any, ref: str) -> frozenset[str] | None:
    """Ask the operator's trusted platform service for a fresh audience assertion."""
    path = os.getenv("LING_GROUP_HISTORY_SOCKET")
    account = connector.configured_account_id
    namespace, sep, group = ref.partition(":group:")
    if (not path or not os.path.isabs(path) or not account or not sep
            or namespace != connector.instance_id or not group or ":" in group or len(group) > 128
            or getattr(connector, "login_account_mismatch", False)
            or getattr(connector, "_ling_runtime_active", True) is False):
        return None
    key = getattr(connector, "_ling_instance_key", (connector.connector_id, namespace))
    if key[0] != connector.connector_id:
        return None
    challenge = dict(
        version="ling.group-visibility.v1", nonce=secrets.token_hex(24),
        channel=key[0], instance=key[1], account=account, group=group,
    )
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
                or response.get("audience") != "all_current_members"
                or connector.configured_account_id != account
                or getattr(connector, "_ling_runtime_active", True) is False):
            return None
        ids = response.get("visible_message_ids")
        if (not isinstance(ids, list) or len(ids) > 2000
                or not all(isinstance(mid, str) and 0 < len(mid) <= 128 and mid == mid.strip() for mid in ids)):
            return None
        return frozenset(ids)
    except (OSError, ValueError, asyncio.IncompleteReadError, asyncio.LimitOverrunError):
        return None
