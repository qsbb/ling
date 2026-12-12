"""Authenticated event handles. Store only bound, short-lived protocol references.

No raw event/markdown/button text or original join token crosses the tool boundary.
The intake caller verifies transport; an HTTP caller cannot set this trust bit.
"""

from __future__ import annotations

import hashlib
import json
from datetime import UTC, datetime
from typing import Any

from sqlalchemy import select

from ling.capabilities.qq_state import BoundScope, QQBoundReference, get_ref, keybox, remember
from ling.infra.db import session_scope
from ling.ports.channel import ChannelError

from .surfaces import GUILD_ID, NATIVE, SEGMENT, guild_message, target

REL = {"FRIEND_ADD", "FRIEND_DEL", "GROUP_ADD_ROBOT", "GROUP_DEL_ROBOT"}
PUSH = {"C2C_MSG_RECEIVE", "C2C_MSG_REJECT", "GROUP_MSG_RECEIVE", "GROUP_MSG_REJECT"}
EVENT_REPLY = {
    "FRIEND_ADD",
    "GROUP_ADD_ROBOT",
    "C2C_MSG_RECEIVE",
    "GROUP_MSG_RECEIVE",
    "INTERACTION_CREATE",
}
MESSAGES = {
    "C2C_MESSAGE_CREATE",
    "GROUP_AT_MESSAGE_CREATE",
    "GROUP_MESSAGE_CREATE",
    "AT_MESSAGE_CREATE",
    "MESSAGE_CREATE",
    "DIRECT_MESSAGE_CREATE",
}
# Only event kinds are retained here; no names, participants, private thread bodies or discovered channel IDs.
WITHDRAW = {
    "PUBLIC_MESSAGE_DELETE": "guild_channel",
    "MESSAGE_DELETE": "guild_full_messages",
    "DIRECT_MESSAGE_DELETE": "guild_dm",
}
GUILD_EVENT_SCOPES = {
    "MESSAGE_AUDIT_PASS": "guild_message_audit",
    "MESSAGE_AUDIT_REJECT": "guild_message_audit",
    "MESSAGE_REACTION_ADD": "guild_reactions",
    "MESSAGE_REACTION_REMOVE": "guild_reactions",
    "FORUM_PUBLISH_AUDIT_RESULT": "guild_forum",
    **{
        k: "guild_audio_actions"
        for k in ("AUDIO_START", "AUDIO_FINISH", "AUDIO_ON_MIC", "AUDIO_OFF_MIC")
    },
    **{
        f"{kind}_{verb}": "guild_events"
        for kind in ("GUILD", "CHANNEL")
        for verb in ("CREATE", "UPDATE", "DELETE")
    },
    **{f"GUILD_MEMBER_{v}": "guild_members" for v in ("ADD", "UPDATE", "REMOVE")},
    **{f"AUDIO_OR_LIVE_CHANNEL_MEMBER_{v}": "guild_audio_events" for v in ("ENTER", "EXIT")},
    **{
        f"{prefix}_{obj}_{v}": "guild_forum"
        for prefix in ("FORUM", "OPEN_FORUM")
        for obj in ("THREAD", "POST", "REPLY")
        for v in (("CREATE", "UPDATE", "DELETE") if obj == "THREAD" else ("CREATE", "DELETE"))
    },
}
ADMIN_EVENTS = {"GROUP_JOIN_REQUEST", "GROUP_MEMBER_ADD", "GROUP_MEMBER_REMOVE"}
EVENTS = (
    set(GUILD_EVENT_SCOPES)
    | set(WITHDRAW)
    | REL
    | PUSH
    | ADMIN_EVENTS
    | {"INTERACTION_CREATE", "SUBSCRIBE_MESSAGE_STATUS"}
    | MESSAGES
)


def atom(v: Any) -> str:
    return v if isinstance(v, str) and SEGMENT.fullmatch(v) else ""


def scope(actor: str, instance: str, receiver: str) -> BoundScope:
    return BoundScope(actor, instance, receiver, "", "", "")


def locator(ref: str) -> str:
    return hashlib.sha256(ref.encode()).hexdigest()


def factory(conn: Any) -> Any:
    return getattr(conn, "_official_session", session_scope)


def stamp(v: Any) -> float:
    try:
        if isinstance(v, (float, int)) and not isinstance(v, bool):
            return float(v)
        return datetime.fromisoformat(str(v).replace("Z", "+00:00")).timestamp()
    except (ValueError, OSError, OverflowError):
        return 0


async def observe(
    *,
    app: Any,
    connector: Any,
    payload: dict[str, Any],
    instance: tuple[str, str] | None,
    transport_verified: bool,
) -> dict[str, Any] | None:
    typ = payload.get("t")
    if typ not in EVENTS:
        return None
    reject = {"accepted": False, "reason": "invalid_or_unsubscribed_official_event"}
    if (
        not transport_verified
        or not instance
        or instance[0] != "qqbot"
        or payload.get("op", 0) != 0
    ):
        return reject
    receiver = connector.configured_account_id
    data = payload.get("d")
    if (
        not isinstance(data, dict)
        or not receiver
        or any(
            x is not None and str(x) != receiver
            for x in (
                payload.get("app_id"),
                data.get("application_id"),
                payload.get("application_id"),
            )
        )
    ):
        return reject
    s = scope(app.state.settings.actor_id, instance[1], receiver)
    connector._official_binding = s
    scopes = connector.config.official_scopes
    if (
        (typ in ADMIN_EVENTS and "group_admin" not in scopes)
        or (typ == "INTERACTION_CREATE" and "interaction" not in scopes)
        or (typ == "SUBSCRIBE_MESSAGE_STATUS" and "subscription" not in scopes)
        or (typ.startswith("GROUP_") and not connector.config.supports_group)
        or (typ == "GROUP_MESSAGE_CREATE" and not connector.config.accept_full_group)
    ):
        return reject
    native = payload.get("id")
    native = native if isinstance(native, str) and NATIVE.fullmatch(native) else ""
    when = stamp(data.get("timestamp"))
    facts: list[tuple[str, dict[str, Any], str, int]] = []
    group = atom(data.get("group_openid"))
    person = atom(data.get("openid") or data.get("user_openid"))
    member = atom(data.get("member_openid"))
    kind, peer = ("group", group) if typ.startswith("GROUP_") else ("private", person)
    if typ in WITHDRAW:
        if WITHDRAW[typ] not in scopes:
            return reject
        message = data.get("message")
        if not isinstance(message, dict):
            return reject
        gid, ch, mid = message.get("guild_id"), message.get("channel_id"), message.get("id")
        if (
            not isinstance(gid, str)
            or not GUILD_ID.fullmatch(gid)
            or not isinstance(mid, str)
            or not NATIVE.fullmatch(mid)
        ):
            return reject
        if typ == "DIRECT_MESSAGE_DELETE":
            ref = f"{connector.instance_id}:private:guilddm.{gid}"
        else:
            if (
                "guild_channel" not in scopes
                or not isinstance(ch, str)
                or not GUILD_ID.fullmatch(ch)
            ):
                return reject
            ref = f"{connector.instance_id}:group:guild.{gid}.{ch}"
        from ling.domains.conversation.service import ConversationService
        from ling.infra.models import Window

        async with factory(connector)() as db:
            known = await db.scalar(
                select(Window.id)
                .where(
                    Window.channel == "qqbot",
                    Window.actor_id == s.actor,
                    Window.origin_scope == "qqbot",
                    Window.origin_status == "known",
                    Window.origin_instance_id == instance[1],
                    Window.platform_account_ref == receiver,
                    Window.connector_window_ref == ref,
                )
                .limit(1)
            )
            if known:
                outcome = await ConversationService(db, actor_id=s.actor).retract_message(
                    window_ref=ref, platform_message_id=mid, trusted_instance_key=instance
                )
                return {"accepted": True, "status": outcome.status, "decision": "no_reply"}
        return {"accepted": True, "status": "unmatched", "decision": "no_reply"}
    if typ in GUILD_EVENT_SCOPES:
        if "guild_channel" not in scopes or GUILD_EVENT_SCOPES[typ] not in scopes:
            return reject
        guild_wide = typ in {"GUILD_CREATE", "GUILD_UPDATE", "GUILD_DELETE"} or typ.startswith(
            "GUILD_MEMBER_"
        )
        gid = (
            data.get("id")
            if typ in {"GUILD_CREATE", "GUILD_UPDATE", "GUILD_DELETE"}
            else data.get("guild_id")
        )
        ch = data.get("id") if typ.startswith("CHANNEL_") else data.get("channel_id")
        # Legacy forum samples use numeric JSON IDs; never accept booleans/floats.
        if type(gid) is int:
            gid = str(gid)
        if type(ch) is int:
            ch = str(ch)
        if (
            not isinstance(gid, str)
            or not GUILD_ID.fullmatch(gid)
            or (not guild_wide and (not isinstance(ch, str) or not GUILD_ID.fullmatch(ch)))
        ):
            return reject
        ref = (
            f"guild-lifecycle/{connector.instance_id}/{gid}"
            if guild_wide
            else f"{connector.instance_id}:group:guild.{gid}.{ch}"
        )
        # Gateway dispatch can omit an envelope ID. Hash its signed payload for replay
        # de-duplication; never store the original private content/sender.
        event_key = (
            native
            or hashlib.sha256(
                json.dumps(
                    [typ, payload.get("s"), data], sort_keys=True, separators=(",", ":")
                ).encode()
            ).hexdigest()
        )
        facts.append(("guild_event", {"event": typ}, event_key, 600))
    elif typ in MESSAGES:
        # Let normal ingress validate and deliver ordinary messages; only the
        # witnessed attachments/message IDs for this surface become locators.
        try:
            guild = guild_message(payload, scopes, connector.instance_id)
        except ChannelError:
            return reject
        author = data.get("author")
        if not isinstance(author, dict) or author.get("bot") is True:
            return reject
        if guild:
            ref = guild[0]
        else:
            if kind == "private":
                peer = atom(author.get("user_openid") or author.get("union_openid"))
            elif not atom(author.get("member_openid") or author.get("union_openid")):
                return reject
            ref = f"{connector.instance_id}:{kind}:{peer}"
        mid = data.get("id")
        mid = mid if isinstance(mid, str) and NATIVE.fullmatch(mid) else ""
        if not mid or (not guild and not peer):
            return reject
        if guild and "guild_channel" in scopes and typ in {"AT_MESSAGE_CREATE", "MESSAGE_CREATE"}:
            facts.append(("guild_msg", {"mid": mid}, mid, 600))
        if (
            kind == "group"
            and not guild
            and "group_admin" in scopes
            and (author_id := atom(author.get("member_openid")))
        ):
            facts.append(("member", {"member": author_id, "mid": mid}, mid, 600))
        from ling.kernel.access import check_access
        from ling.kernel.visibility import group_id_from_window_ref

        settings = app.state.settings
        sender = (
            guild[1]
            if guild
            else (
                atom(author.get("member_openid") or author.get("union_openid"))
                if kind == "group"
                else peer
            )
        )
        if not check_access(
            sender,
            mode=settings.access_mode,
            allow_list=settings.access_list,
            group_id=group_id_from_window_ref(ref),
            allow_groups=settings.access_groups,
        ).observable:
            return (
                None  # Ordinary gate emits its own access diagnostic, with zero retained handles.
            )
        for i, a in enumerate(
            (data.get("attachments") or [])[:8] if isinstance(data.get("attachments"), list) else []
        ):
            if isinstance(a, dict) and isinstance(a.get("url"), str) and len(a["url"]) <= 2000:
                facts.append(
                    (
                        "media",
                        {"url": a["url"], "mid": mid, "mime": str(a.get("content_type", ""))[:100]},
                        f"{mid}:{i}",
                        300,
                    )
                )
    else:
        if typ == "INTERACTION_CREATE":
            scene = data.get("scene")
            if scene not in {"group", "c2c"} or data.get("application_id") != receiver:
                return reject
            kind, peer = ("group", group) if scene == "group" else ("private", person)
            if kind == "group" and not connector.config.supports_group:
                return reject
            if data.get("type") in (11, 12) and atom(data.get("id")):
                facts.append(("interaction", {"id": data["id"]}, data["id"], 60))
        if not peer:
            return reject
        ref = f"{connector.instance_id}:{kind}:{peer}"
        if typ in REL | PUSH:
            now = datetime.now(UTC).timestamp()
            if not now - 86400 < when <= now + 60:
                return reject
            facts.append(
                (
                    "relation" if typ in REL else "push",
                    {"event": typ, "at": when},
                    native or f"{typ}:{when}",
                    max(1, min(86400, int(when + 86400 - now))),
                )
            )
        elif typ == "GROUP_JOIN_REQUEST":
            token = data.get("join_request_id")
            if (
                not member
                or not isinstance(token, str)
                or not 0 < len(token) <= 1024
                or not token.isprintable()
            ):
                return reject
            if data.get("auto_approved") is None:
                facts.append(("request", {"member": member, "token": token}, token, 86400))
        elif typ in {"GROUP_MEMBER_ADD", "GROUP_MEMBER_REMOVE"} and member:
            facts.append(
                (
                    "member" if typ.endswith("_ADD") else "left",
                    {"member": member},
                    native or f"{typ}:{member}:{when}",
                    86400,
                )
            )
        elif typ == "SUBSCRIBE_MESSAGE_STATUS":
            for item in (
                (data.get("result") or [])[:32] if isinstance(data.get("result"), list) else []
            ):
                if isinstance(item, dict) and item.get("op") in (1, 2):
                    template = item.get("template_id")
                    if isinstance(template, int) and template > 0:
                        facts.append(
                            (
                                "subscription",
                                {"template": template, "enabled": item["op"] == 1},
                                f"{template}:{item.get('update_ts')}:{item['op']}",
                                86400,
                            )
                        )
        if typ in EVENT_REPLY and native:
            facts.append(("event_reply", {"id": native}, native, 240))
    if facts:
        async with factory(connector)() as db:
            for name, value, key, ttl in facts:
                await remember(
                    db,
                    s,
                    keybox(connector),
                    kind="qo_" + name,
                    value=value,
                    target=locator(ref),
                    event_key=f"{ref}/{key}",
                    ttl=ttl,
                )
    if typ in MESSAGES:
        return None
    return {"accepted": True, "status": "official_event_observed", "decision": "no_reply"}


async def entries(
    conn: Any, s: BoundScope, ref: str, kinds: set[str], *, include_values: bool = False
) -> list[dict[str, Any]]:
    target(ref, conn.instance_id)
    return await _entries(conn, s, ref, kinds, include_values=include_values)


async def guild_events(conn: Any, s: BoundScope, ref: str) -> list[str]:
    t = target(ref, conn.instance_id)
    if t.surface != "guild_channel":
        return []
    items = await _entries(conn, s, ref, {"guild_event"}, include_values=True)
    items += await _entries(
        conn,
        s,
        f"guild-lifecycle/{conn.instance_id}/{t.guild}",
        {"guild_event"},
        include_values=True,
    )
    return [
        r["value"]["event"]
        for r in items
        if GUILD_EVENT_SCOPES.get(r["value"].get("event")) in conn.config.official_scopes
    ]


async def _entries(
    conn: Any, s: BoundScope, ref: str, kinds: set[str], *, include_values: bool = False
) -> list[dict[str, Any]]:
    async with factory(conn)() as db:
        stmt = (
            select(QQBoundReference)
            .where(
                QQBoundReference.instance == s.instance,
                QQBoundReference.receiver == s.receiver,
                QQBoundReference.actor == s.actor,
                QQBoundReference.target == locator(ref),
                QQBoundReference.window_id == "",
                QQBoundReference.subject == "",
                QQBoundReference.kind.in_({"qo_" + k for k in kinds}),
                QQBoundReference.claimed_by.is_(None),
                QQBoundReference.expires > datetime.now(UTC),
            )
            .order_by(QQBoundReference.expires.desc())
        )
        rows = (await db.scalars(stmt if kinds == {"push", "relation"} else stmt.limit(80))).all()
        return [
            {
                "ref": r.id,
                "kind": r.kind[3:],
                **(
                    {"value": json.loads(keybox(conn).decrypt(r.ciphertext))}
                    if include_values
                    else {}
                ),
            }
            for r in rows
        ]


async def resolve(
    conn: Any, s: BoundScope, ref: str, handle: str, kind: str, *, claim: str | None = None
) -> dict[str, Any]:
    async with factory(conn)() as db:
        value, _ = await get_ref(
            db, s, keybox(conn), handle, {"qo_" + kind}, target=locator(ref), claim=claim
        )
        return value


async def active_in(db: Any, window_id: str, native: str) -> bool:
    from ling.infra.models import IdempotencyKey, Message
    from ling.infra.platform_messages import PLATFORM_MESSAGE_ID_SCOPE

    return bool(
        await db.scalar(
            select(Message.id)
            .join(IdempotencyKey, IdempotencyKey.key == Message.id)
            .where(
                Message.window_id == window_id,
                Message.role == "user",
                Message.retracted_at.is_(None),
                Message.recalled_at.is_(None),
                Message.memory_hidden_at.is_(None),
                IdempotencyKey.scope == PLATFORM_MESSAGE_ID_SCOPE,
                IdempotencyKey.result_ref == native,
            )
            .limit(1)
        )
    )


async def active_source(conn: Any, window_id: str, native: str) -> bool:
    async with factory(conn)() as db:
        return await active_in(db, window_id, native)


async def push_allowed(conn: Any, ref: str) -> bool:
    s = getattr(conn, "_official_binding", None)
    if s is None or s.receiver != conn.configured_account_id or not conn.config.supports_proactive:
        return False
    rows = await entries(conn, s, ref, {"push", "relation"}, include_values=True)
    latest: dict[str, tuple[float, bool]] = {}
    removed = 0.0
    for r in rows:
        val = r["value"]
        enabled = val["event"] in {
            "GROUP_ADD_ROBOT",
            "FRIEND_ADD",
            "C2C_MSG_RECEIVE",
            "GROUP_MSG_RECEIVE",
        }
        if r["kind"] == "relation" and not enabled:
            removed = max(removed, val["at"])
        old = latest.get(r["kind"])
        if old is None or val["at"] > old[0] or (val["at"] == old[0] and not enabled):
            latest[r["kind"]] = (val["at"], enabled)
    granted = latest.get("push", (0, False))
    return granted[1] and granted[0] > removed and latest.get("relation", (0, True))[1]
