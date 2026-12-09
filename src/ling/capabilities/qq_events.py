"""Authenticated QQ request and invitation ingress; deliberately not a chat turn."""

from __future__ import annotations

import re
from typing import Any

from ling.capabilities.qq_state import BoundScope, keybox, remember
from ling.infra.db import session_scope

_ID = re.compile(r"^[1-9][0-9]{0,19}$")


async def observe_event(
    *,
    app: Any,
    connector: Any,
    payload: dict[str, Any],
    instance: tuple[str, str] | None,
    transport_verified: bool,
) -> dict[str, Any] | None:
    if not instance:
        return None
    if instance[0] == "qqbot":
        from ling.capabilities import qq_official

        return await qq_official.observe_event(
            app=app,
            connector=connector,
            payload=payload,
            instance=instance,
            transport_verified=transport_verified,
        )
    if (
        instance[0] == "onebot"
        and payload.get("post_type") == "notice"
        and payload.get("notice_type") == "group_increase"
    ):
        hook = getattr(connector, "_qq_membership_notice", None)
        if hook is None:
            return None
        await hook(
            app=app,
            connector=connector,
            payload=payload,
            instance=instance,
            transport_verified=transport_verified,
        )
        return None
    if instance[0] != "onebot" or payload.get("post_type") != "request":
        return None
    request = str(payload.get("request_type") or "")
    kind = (
        "friend" if request == "friend" else payload.get("sub_type") if request == "group" else ""
    )
    if not transport_verified or kind not in {"friend", "invite", "add"}:
        return {"accepted": False, "reason": "unverified_qq_request"}
    receiver = str(payload.get("self_id") or "")
    user = str(payload.get("user_id") or "")
    group = str(payload.get("group_id") or "")
    flag = payload.get("flag")
    if (
        not _ID.fullmatch(receiver)
        or not _ID.fullmatch(user)
        or (kind != "friend" and not _ID.fullmatch(group))
        or not isinstance(flag, str)
        or not 0 < len(flag) <= 512
        or not flag.isprintable()
        or await connector.verified_recovery_receiver(refresh=True) != receiver
    ):
        return {"accepted": False, "reason": "request_binding_invalid"}
    from time import time

    timestamp = payload.get("time")
    ttl = 86400
    if type(timestamp) is not int or not time() - ttl < timestamp <= time() + 30:
        return {"accepted": False, "reason": "stale_or_undated_request"}
    ttl = max(1, min(ttl, int(timestamp + ttl - time())))
    scope = BoundScope(
        app.state.settings.actor_id, connector.instance_id, receiver, "", "", "", False, instance[1]
    )
    async with session_scope() as db:
        await remember(
            db,
            scope,
            keybox(connector),
            kind="req_" + kind,
            value={"flag": flag, "group": group, "applicant": user, "type": kind},
            target=user if kind == "friend" else group,
            event_key=flag,
            ttl=ttl,
        )
    return {"accepted": True, "status": "request_observed", "decision": "no_reply"}
