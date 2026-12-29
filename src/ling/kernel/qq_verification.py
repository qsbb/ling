"""Reserve only a complete verification instruction. It never becomes dialogue."""

from __future__ import annotations

from typing import Any

from ling.domains.identity import qq_claim


def receiver_for(app: Any, connector: Any, instance: str) -> qq_claim.Receiver | None:
    if getattr(connector, "login_account_mismatch", False):
        return None
    return configured_receiver(app, connector, instance)


def configured_receiver(app: Any, connector: Any, instance: str) -> qq_claim.Receiver | None:
    """Expected identity for a fresh login probe. Not proof of a matching login."""
    account = getattr(connector, "configured_account_id", None)
    if (not account or not account.isascii() or not account.isdecimal()
            or getattr(connector, "_ling_runtime_active", True) is False
            or getattr(connector, "_ling_instance_key", ("onebot", instance)) != ("onebot", instance)):
        return None
    return qq_claim.Receiver(
        app.state.settings.actor_id, instance, connector.instance_id, account,
        getattr(connector, "_ling_config_generation", 0) or 0,
    )


def _contains(value: object) -> bool:
    if isinstance(value, str):
        return qq_claim.PREFIX in value and qq_claim.COMMAND.search(value) is not None
    if isinstance(value, list):
        return any(_contains(item) for item in value)
    if isinstance(value, dict):
        return any(_contains(item) for item in value.values())
    return False


def instruction(payload: dict) -> str | None:
    """None for ordinary traffic, empty for a reserved instruction in an invalid context."""
    message = payload.get("message")
    raw = payload.get("raw_message")
    if not _contains(message) and not _contains(raw):
        return None
    if (payload.get("post_type") != "message" or payload.get("message_type") != "private"
            or payload.get("sub_type") not in (None, "friend", "other") or payload.get("group_id")
            or payload.get("anonymous") or payload.get("reply") or payload.get("reply_to")):
        return ""
    if isinstance(message, list) and len(message) == 1:
        part = message[0]
        if isinstance(part, dict) and part.get("type") == "text" and isinstance(part.get("data"), dict):
            message = part["data"].get("text")
    if (not isinstance(message, str) or not qq_claim.COMMAND.fullmatch(message.strip())
            or (raw and (not isinstance(raw, str) or raw.strip() != message.strip()))):
        return ""
    return message.strip()


async def verify_origin(
    app: Any, connector: Any, instance: str, payload: dict, command: str, *, transport_verified: bool,
) -> qq_claim.Receiver | None:
    route = receiver_for(app, connector, instance)
    user = str(payload.get("user_id") or "")
    mid = str(payload.get("message_id") or "")
    if (not route or user == route.account or str(payload.get("self_id")) != route.account
            or not mid or len(mid) > 64 or not mid.isascii() or not mid.removeprefix("-").isdecimal()
            or type(payload.get("time")) is not int):
        return None
    if not transport_verified:
        # Unsigned local HTTP and legacy WS remain supported. Confirm the native
        # sender on the bot's action channel instead of trusting self-reported IDs.
        verify = getattr(connector, "verify_private_message", None)
        if not callable(verify) or not await verify(mid, user, command):
            return None
    return route
