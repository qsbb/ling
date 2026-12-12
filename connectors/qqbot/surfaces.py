"""Business-target grammar for QQ OpenAPI. No model-supplied URLs or paths."""

from __future__ import annotations

import re
from dataclasses import dataclass
from typing import Any

from ling.ports.channel import ChannelError, ChannelErrorKind

SEGMENT = re.compile(r"[A-Za-z0-9_-]{1,128}")
# Native message/event IDs can include dots and base64 padding (ROBOT1.0_…).
# No slash, percent or dot-only path segment; peers are still stricter OpenIDs.
NATIVE = re.compile(r"[A-Za-z0-9_-][A-Za-z0-9_.=+-]{0,127}")
GUILD_ID = re.compile(r"[0-9]{1,24}")


def gateway_intents(scopes: frozenset[str]) -> int:
    bits = 1 << 25  # GROUP_AND_C2C_EVENT
    for name, bit in (
        ("guild_channel", 30),
        ("guild_events", 0),
        ("guild_full_messages", 9),
        ("guild_message_audit", 27),
        ("guild_audio_actions", 29),
        ("guild_members", 1),
        ("guild_forum", 28),
        # OPEN_FORUM and voice membership have documented event schemas but no verified
        # bit in the currently published gateway manifest; use verified callbacks only.
        ("guild_dm", 12),
        ("group_admin", 24),
        ("interaction", 26),
        ("guild_reactions", 10),
    ):
        if name in scopes:
            bits |= 1 << bit
    return bits


@dataclass(frozen=True)
class Target:
    surface: str
    peer: str
    guild: str = ""

    @property
    def path(self) -> str:
        return (
            {
                "private": "/v2/users",
                "group": "/v2/groups",
                "guild_channel": "/channels",
                "guild_dm": "/dms",
            }[self.surface]
            + "/"
            + self.peer
        )


def target(ref: object, instance: str) -> Target:
    parts = str(ref or "").split(":")
    if len(parts) == 3 and parts[0] == instance:
        kind, key = parts[1:]
        # The group/private slot expresses visibility; the qualified target is a
        # different protocol namespace. Dots are not legal OpenID segments.
        ids = key.split(".")
        if (
            kind == "group"
            and len(ids) == 3
            and ids[0] == "guild"
            and all(GUILD_ID.fullmatch(i) for i in ids[1:])
        ):
            return Target("guild_channel", ids[2], ids[1])
        if (
            kind == "private"
            and len(ids) == 2
            and ids[0] == "guilddm"
            and GUILD_ID.fullmatch(ids[1])
        ):
            return Target("guild_dm", ids[1])
        if kind in {"group", "private"} and SEGMENT.fullmatch(key):
            return Target(kind, key)
    raise ChannelError(ChannelErrorKind.rejected, "QQ 窗口或实例不匹配")


def guild_message(
    payload: dict[str, Any], scopes: frozenset[str], instance: str
) -> tuple[str, str, str] | None:
    typ, data = payload.get("t"), payload.get("d")
    if typ not in {"AT_MESSAGE_CREATE", "DIRECT_MESSAGE_CREATE", "MESSAGE_CREATE"}:
        return None
    kind = "guild_dm" if typ == "DIRECT_MESSAGE_CREATE" else "guild_channel"
    if typ == "MESSAGE_CREATE" and "guild_full_messages" not in scopes:
        raise ChannelError(ChannelErrorKind.unsupported, "私域频道全量消息未授予")
    if kind not in scopes:
        raise ChannelError(ChannelErrorKind.unsupported, "频道(guild)产品未在本实例启用")
    if payload.get("op", 0) != 0 or not isinstance(data, dict):
        raise ChannelError(ChannelErrorKind.rejected, "无效频道事件")
    author = data.get("author")
    if isinstance(author, dict) and author.get("bot") is True:
        raise ChannelError(ChannelErrorKind.unsupported, "忽略机器人回声")
    user = author.get("id") if isinstance(author, dict) else None
    guild, channel, mid = data.get("guild_id"), data.get("channel_id"), data.get("id")
    if (
        not all(isinstance(v, str) and GUILD_ID.fullmatch(v) for v in (user, guild))
        or not isinstance(mid, str)
        or not NATIVE.fullmatch(mid)
    ):
        raise ChannelError(ChannelErrorKind.rejected, "频道事件缺少独立身份或消息锚")
    if kind == "guild_channel":
        if not isinstance(channel, str) or not GUILD_ID.fullmatch(channel):
            raise ChannelError(ChannelErrorKind.rejected, "缺少子频道身份")
        ref = f"{instance}:group:guild.{guild}.{channel}"
    else:
        ref = f"{instance}:private:guilddm.{guild}"
    return ref, f"guilduser.{user}", mid
