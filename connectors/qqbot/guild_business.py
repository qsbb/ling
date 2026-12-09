"""Fixed QQ guild business routes; no arbitrary platform dispatcher."""

from __future__ import annotations

from time import time
from typing import Any, NoReturn
from urllib.parse import parse_qs, urlencode, urlsplit

from ling.capabilities.qq_state import BoundScope, ScopeError, keybox, remember
from ling.ports.channel import ChannelError, ChannelErrorKind

from . import evidence
from .guild_catalog import GUILD
from .surfaces import GUILD_ID, NATIVE, Target


def fail(message: str) -> NoReturn:
    raise ScopeError(message)


def check(condition: Any) -> None:
    if not condition:
        raise ChannelError(ChannelErrorKind.uncertain, "没有取得与当前官方对象匹配的原生回执")


def result(
    status: str, kind: str, msg: str, *, data: dict | None = None, ref: str | None = None
) -> dict:
    return {
        "status": status,
        "evidence_type": kind,
        "safe_summary": msg,
        **({"data": data} if data is not None else {}),
        **({"evidence_ref": ref} if ref else {}),
    }


def obs(data: dict) -> dict:
    return result("observed", "scoped_guild_read", "已读取本次授权的频道对象", data=data)


def ok(code: str, ref: str | None = None) -> dict:
    return result("succeeded", code, "原生接口已确认该动作；不代表附带动作或成员端已读", ref=ref)


def gid(x: Any) -> bool:
    return isinstance(x, str) and GUILD_ID.fullmatch(x) is not None


def token(x: Any) -> bool:
    return isinstance(x, str) and NATIVE.fullmatch(x) is not None and x != "all"


class Context:
    def __init__(self, c: Any, w: Any, s: BoundScope, t: Target, op: str, args: dict):
        self.c, self.w, self.s, self.t, self.op, self.a = c, w, s, t, op, args
        self.ref = w.connector_window_ref
        self.channel = t.peer
        self.guild = t.guild
        self.base = "/guilds/" + self.guild
        self.chinfo: dict = {}

    @property
    def ch(self) -> str:
        return "/channels/" + self.channel

    async def request(
        self, method: str, path: str, body: dict | None = None, *, status: tuple[int, ...] = (200,)
    ) -> Any:
        code, data = await self.c._request_with_retry(
            method, path, body, allow_retry=True, with_status=True
        )
        check(code in status)
        return data

    async def empty(
        self, method: str, path: str, body: dict | None = None, *, status: tuple[int, ...] = (204,)
    ) -> dict:
        data = await self.request(method, path, body, status=status)
        check(data == {})
        return ok("native_" + self.op)

    async def remember(
        self,
        kind: str,
        native: str,
        *,
        channel: str = "",
        label: str = "",
        extra: dict | None = None,
    ) -> str:
        check(token(native))
        v = {
            "id": native,
            "guild": self.guild,
            "channel": channel,
            "label": str(label)[:96],
            **(extra or {}),
        }
        async with evidence.factory(self.c)() as db:
            return await remember(
                db,
                self.s,
                keybox(self.c),
                kind="qo_g_" + kind,
                value=v,
                target=evidence.locator(self.ref),
                event_key=f"{self.ref}/{kind}/{channel}/{native}/{v.get('view', '')}/{int(time()) // 120}",
                ttl=600,
            )

    async def read(
        self, key: str, kind: str, *, channel: str | None = None, value: str | None = None
    ) -> dict:
        v = await evidence.resolve(self.c, self.s, self.ref, value or self.a[key], "g_" + kind)
        if (
            v.get("guild") != self.guild
            or (channel is not None and v.get("channel") != channel)
            or not token(v.get("id"))
        ):
            fail("guild_object_not_bound")
        return v

    async def choose_channel(self) -> None:
        if self.a.get("channel_ref", "current") != "current":
            self.channel = (await self.read("channel_ref", "channel"))["id"]
        data = await self.request("GET", self.ch)
        if (
            not isinstance(data, dict)
            or data.get("guild_id") != self.guild
            or data.get("id") != self.channel
        ):
            fail("guild_channel_not_bound")
        if self.channel != self.t.peer and data.get("private_type") != 0:
            fail("cross_window_private_channel")
        self.chinfo = data

    async def admin(self) -> None:
        me = await self.request("GET", "/users/@me")
        if not isinstance(me, dict) or me.get("bot") is not True or not gid(me.get("id")):
            fail("guild_bot_identity_missing")
        member = await self.request("GET", self.base + "/members/" + me["id"])
        if (
            not isinstance(member, dict)
            or not isinstance(member.get("user"), dict)
            or member["user"].get("id") != me["id"]
            or not isinstance(member.get("roles"), list)
            or not {"2", "4"}.intersection(member["roles"])
        ):
            fail("guild_admin_missing")


async def execute(c: Any, w: Any, s: BoundScope, t: Target, name: str, a: dict[str, Any]) -> dict:
    if name == "share_link":
        data = await c._post("/v2/generate_url_link", {})
        item = data.get("data") if isinstance(data, dict) else None
        url = item.get("url") if isinstance(item, dict) else None
        if not isinstance(url, str) or len(url) > 2048:
            fail("invalid_generated_url")
        p = urlsplit(url)
        check(
            p.scheme == "https"
            and p.hostname in {"qun.qq.com", "bot.qq.com"}
            and not p.username
            and not p.password
            and p.netloc in {"qun.qq.com", "bot.qq.com"}
        )
        queried = parse_qs(p.query).get("robot_appid")
        if queried != [c.configured_account_id]:
            fail("wrong_bot")
        return result(
            "observed",
            "generated_share_link",
            "生成本 App 的分享链接；未发送、未加好友、未入群",
            data={"url": url},
        )
    x = Context(c, w, s, t, name, a)
    await x.choose_channel()
    if GUILD[name].write and name not in {
        "forum_publish",
        "mic_join",
        "mic_leave",
        "guild_dm_open",
    }:
        await x.admin()
    if name == "guild_dm_open":
        mid = (await x.read("member_ref", "member"))["id"]
        member = await x.request("GET", x.base + "/members/" + mid)
        if (
            not isinstance(member, dict)
            or not isinstance(member.get("user"), dict)
            or member["user"].get("id") != mid
            or member["user"].get("bot") is not False
        ):
            fail("member_not_verified")
        d = await x.request(
            "POST", "/users/@me/dms", {"recipient_id": mid, "source_guild_id": x.guild}
        )
        check(
            isinstance(d, dict)
            and gid(d.get("guild_id"))
            and gid(d.get("channel_id"))
            and str(d.get("create_time", "")).isdigit()
        )
        return ok("native_dm_created")
    if name == "guild_recall_source":
        original = await evidence.resolve(c, s, x.ref, a["handle"], "guild_msg")
        mid = original.get("mid")
        if (
            not isinstance(mid, str)
            or not token(mid)
            or not await evidence.active_source(c, w.id, mid)
        ):
            fail("source_withdrawn")
        await evidence.resolve(c, s, x.ref, a["handle"], "guild_msg", claim="guild_recall")
        return await x.empty("DELETE", x.ch + "/messages/" + mid + "?hidetip=false", status=(200,))
    if name in {
        "channel_info",
        "guild_info",
        "channel_list",
        "channel_create",
        "channel_rename",
        "channel_delete",
        "guild_settings",
    }:
        if name == "guild_info":
            raw = await x.request("GET", x.base)
            check(isinstance(raw, dict) and raw.get("id") == x.guild)
            return obs(
                {
                    k: raw[k]
                    for k in ("name", "member_count", "max_members")
                    if isinstance(raw.get(k), (str, int))
                }
            )
        if name == "channel_info":
            return obs(
                {
                    k: x.chinfo[k]
                    for k in ("name", "type", "private_type", "speak_permission")
                    if k in x.chinfo
                }
            )
        if name == "channel_list":
            rows = await x.request("GET", x.base + "/channels")
            check(isinstance(rows, list) and len(rows) <= 2000)
            items = []
            for ch in rows:
                if (
                    not isinstance(ch, dict)
                    or ch.get("guild_id") != x.guild
                    or not gid(ch.get("id"))
                    or (ch["id"] != x.t.peer and ch.get("private_type") != 0)
                ):
                    continue
                label = str(ch.get("name", ""))[:96]
                items.append(
                    {
                        "name": label,
                        "type": ch.get("type"),
                        "channel_ref": await x.remember("channel", ch["id"], label=label),
                    }
                )
            return obs({"items": items})
        if name == "guild_settings":
            raw = await x.request("GET", x.base + "/message/setting")
            check(isinstance(raw, dict) and type(raw.get("disable_push_msg")) is bool)
            # Never list other private channels by ID or reveal where people talk.
            return obs(
                {
                    k: raw[k]
                    for k in ("disable_create_dm", "disable_push_msg", "channel_push_max_num")
                    if k in raw
                }
            )
        if name == "channel_delete":
            return await x.empty("DELETE", x.ch, status=(200,))
        if name == "channel_create":
            typ = {"text": 0, "audio": 2, "forum": 10007}[a["channel_kind"]]
            raw = await x.request(
                "POST", x.base + "/channels", {"name": a["name"], "type": typ, "private_type": 0}
            )
            check(
                isinstance(raw, dict)
                and raw.get("guild_id") == x.guild
                and gid(raw.get("id"))
                and raw.get("name") == a["name"]
                and raw.get("type") == typ
            )
            return ok(
                "guild_channel_created", await x.remember("channel", raw["id"], label=a["name"])
            )
        raw = await x.request("PATCH", x.ch, {"name": a["name"]})
        check(
            isinstance(raw, dict)
            and raw.get("guild_id") == x.guild
            and raw.get("id") == x.channel
            and raw.get("name") == a["name"]
        )
        return ok("guild_channel_renamed")
    if name in {"mic_join", "mic_leave", "channel_online"}:
        if x.chinfo.get("type") not in ((2, 10005) if name == "channel_online" else (2,)):
            fail("wrong_channel_type")
        if name == "channel_online":
            raw = await x.request("GET", x.ch + "/online_nums")
            check(
                isinstance(raw, dict)
                and type(raw.get("online_nums")) is int
                and raw["online_nums"] >= 0
            )
            return obs({"online": raw["online_nums"]})
        return await x.empty(
            "PUT" if name == "mic_join" else "DELETE", x.ch + "/mic", status=(200, 204)
        )
    if name == "guild_announcements_clear":
        return await x.empty("DELETE", x.base + "/announces/all")
    if name == "guild_recommend":
        if len(a["channel_refs"]) != len(a["introductions"]):
            fail("unmatched_introductions")
        channels = []
        for handle, intro in zip(a["channel_refs"], a["introductions"], strict=True):
            obj = await x.read("", "channel", value=handle)
            actual = await x.request("GET", "/channels/" + obj["id"])
            if (
                not isinstance(actual, dict)
                or actual.get("guild_id") != x.guild
                or actual.get("id") != obj["id"]
                or actual.get("private_type") != 0
            ):
                fail("not_public_channel")
            channels.append({"channel_id": obj["id"], "introduce": intro})
        variant = 0 if a["audience"] == "members" else 1
        raw = await x.request(
            "POST",
            x.base + "/announces",
            {"announces_type": variant, "recommend_channels": channels},
        )
        check(
            isinstance(raw, dict)
            and raw.get("guild_id") == x.guild
            and raw.get("announces_type") == variant
            and raw.get("recommend_channels") == channels
        )
        return ok("native_recommendations_set")
    if name in {"guild_announcement", "guild_announcement_remove"}:
        path = x.base + "/announces"
        if name.endswith("_remove"):
            obj = await x.read("announcement_ref", "announce", channel=x.channel)
            return await x.empty("DELETE", path + "/" + obj["id"])
        if x.chinfo.get("private_type") != 0:
            fail("private_content_must_not_be_announced")
        # Public-to-guild disclosure only, with durable local original checked.
        original = await evidence.resolve(c, s, x.ref, a["handle"], "guild_msg")
        mid = original["mid"]
        if (
            not isinstance(mid, str)
            or not token(mid)
            or not await evidence.active_source(c, w.id, mid)
        ):
            fail("source_withdrawn")
        raw = await x.request(
            "POST", path, {"channel_id": x.channel, "message_id": mid, "announces_type": 0}
        )
        check(
            isinstance(raw, dict)
            and raw.get("guild_id") == x.guild
            and raw.get("channel_id") == x.channel
            and raw.get("message_id") == mid
        )
        return ok(
            "guild_announcement_created", await x.remember("announce", mid, channel=x.channel)
        )
    if name in {"pins", "unpin"}:
        if name == "unpin":
            obj = await x.read("pin_ref", "pin", channel=x.channel)
            return await x.empty("DELETE", x.ch + "/pins/" + obj["id"])
        raw = await x.request("GET", x.ch + "/pins")
        check(
            isinstance(raw, dict)
            and raw.get("guild_id") == x.guild
            and raw.get("channel_id") == x.channel
            and isinstance(raw.get("message_ids"), list)
        )
        return obs(
            {
                "pins": [
                    await x.remember("pin", m, channel=x.channel)
                    for m in raw["message_ids"][:20]
                    if token(m)
                ]
            }
        )
    if name.startswith("forum_"):
        if x.chinfo.get("type") != 10007:
            fail("not_forum")
        path = x.ch + "/threads"
        if name == "forum_publish":
            raw = await x.request(
                "PUT", path, {"title": a["title"], "content": a["text"], "format": 1}
            )
            task = raw.get("task_id") if isinstance(raw, dict) else None
            check(token(task))
            return result(
                "submitted", "forum_task_accepted", "已收到发帖任务编号；帖子尚未核实可见", ref=task
            )
        if name != "forum_threads":
            obj = await x.read("thread_ref", "thread", channel=x.channel)
            path += "/" + obj["id"]
            if name == "forum_delete":
                return await x.empty("DELETE", path)
        raw = await x.request("GET", path)
        check(isinstance(raw, dict))
        threads = raw.get("threads") if name == "forum_threads" else [raw.get("thread")]
        check(isinstance(threads, list) and len(threads) <= 1000)
        items = []
        for thread in threads:
            check(
                isinstance(thread, dict)
                and thread.get("guild_id") == x.guild
                and thread.get("channel_id") == x.channel
            )
            info = thread.get("thread_info")
            check(isinstance(info, dict) and token(info.get("thread_id")))
            if name != "forum_threads":
                check(info["thread_id"] == obj["id"])
            label = str(info.get("title", ""))[:96]
            items.append(
                {
                    "title": label,
                    "thread_ref": await x.remember(
                        "thread", info["thread_id"], channel=x.channel, label=label
                    ),
                    **(
                        {"text": str(info.get("content", ""))[:4096]}
                        if name == "forum_read"
                        else {}
                    ),
                }
            )
        return obs(
            {
                "threads": items,
                "finished": raw.get("is_finish") == 1 if name == "forum_threads" else True,
            }
        )
    if name.startswith("schedule"):
        if x.chinfo.get("type") != 10006 or str(x.chinfo.get("application_id", "")) != "1000050":
            fail("not_schedule_channel")
        path = x.ch + "/schedules"
        obj = {}
        if "schedule_ref" in a:
            obj = await x.read("schedule_ref", "schedule", channel=x.channel)
            path += "/" + obj["id"]
        if name == "schedule_delete":
            return await x.empty("DELETE", path)
        if name in {"schedule_create", "schedule_edit"}:
            if a["end_ms"] <= a["start_ms"]:
                fail("invalid_time_range")
            entry = {
                "name": a["name"],
                "start_timestamp": str(a["start_ms"]),
                "end_timestamp": str(a["end_ms"]),
            }
            raw = await x.request(
                "POST" if name == "schedule_create" else "PATCH", path, {"schedule": entry}
            )
            check(
                isinstance(raw, dict)
                and token(raw.get("id"))
                and all(str(raw.get(k)) == v for k, v in entry.items())
                and (not obj or obj["id"] == raw["id"])
            )
            return ok(
                "native_schedule_written",
                await x.remember("schedule", raw["id"], channel=x.channel, label=a["name"]),
            )
        raw = await x.request("GET", path)
        rows = raw if name == "schedules" else [raw]
        check(isinstance(rows, list) and len(rows) <= 1000)
        items = []
        for item in rows:
            check(
                isinstance(item, dict)
                and token(item.get("id"))
                and (not obj or item["id"] == obj["id"])
            )
            label = str(item.get("name", ""))[:96]
            items.append(
                {
                    "name": label,
                    "schedule_ref": await x.remember(
                        "schedule", item["id"], channel=x.channel, label=label
                    ),
                    **{
                        k: str(item[k])[:20]
                        for k in ("start_timestamp", "end_timestamp")
                        if k in item
                    },
                }
            )
        return obs({"schedules": items})
    return await roles(x)


async def roles(x: Context) -> dict:
    a, n = x.a, x.op
    if n in {"guild_roles", "role_create", "role_rename", "role_delete"}:
        path = x.base + "/roles"
        if n == "guild_roles":
            raw = await x.request("GET", path)
            check(
                isinstance(raw, dict)
                and raw.get("guild_id") == x.guild
                and isinstance(raw.get("roles"), list)
            )
            return obs(
                {
                    "roles": [
                        {
                            "name": str(r.get("name", ""))[:96],
                            "role_ref": await x.remember("role", r["id"], label=r.get("name", "")),
                        }
                        for r in raw["roles"]
                        if isinstance(r, dict) and gid(r.get("id"))
                    ]
                }
            )
        rid = (await x.read("role_ref", "role"))["id"] if "role_ref" in a else ""
        if rid and rid in {"1", "2", "4", "5"}:
            fail("builtin_role")
        if rid:
            path += "/" + rid
        if n == "role_delete":
            return await x.empty("DELETE", path)
        raw = await x.request("POST" if n == "role_create" else "PATCH", path, {"name": a["name"]})
        check(
            isinstance(raw, dict)
            and gid(raw.get("role_id"))
            and (not rid or rid == raw["role_id"])
            and isinstance(raw.get("role"), dict)
            and raw["role"].get("name") == a["name"]
            and raw["role"].get("id") == raw["role_id"]
        )
        return ok("native_guild_role", await x.remember("role", raw["role_id"], label=a["name"]))
    if n in {"role_members", "guild_members"}:
        rid = (await x.read("role_ref", "role"))["id"] if "role_ref" in a else ""
        page_name = n + ":" + rid
        cursor = "0"
        if a["cursor"] != "first":
            saved = await x.read("cursor", "page")
            if saved.get("view") != page_name:
                fail("wrong_cursor")
            cursor = saved["id"]
        path = x.base + ("/roles/" + rid + "/members" if rid else "/members")
        raw = await x.request(
            "GET",
            path + "?" + urlencode({"limit": 30, ("start_index" if rid else "after"): cursor}),
        )
        rows = raw.get("data") if rid and isinstance(raw, dict) else raw
        if not isinstance(rows, list) or len(rows) > 400:
            raise ChannelError(ChannelErrorKind.uncertain, "成员列表不可核验")
        items = []
        last = None
        for m in rows:
            user = m.get("user") if isinstance(m, dict) else None
            if not isinstance(user, dict) or not gid(user.get("id")):
                raise ChannelError(ChannelErrorKind.uncertain, "成员身份不可核验")
            label = str(m.get("nick") or user.get("username") or "")[:96]
            items.append(
                {"name": label, "member_ref": await x.remember("member", user["id"], label=label)}
            )
            last = user["id"]
        nxt = raw.get("next") if rid else last
        handle = (
            await x.remember("page", nxt, extra={"view": page_name})
            if isinstance(nxt, str) and nxt not in ("", "0")
            else None
        )
        return obs({"members": items, "next": handle, "complete": handle is None})
    rid = (await x.read("role_ref", "role"))["id"] if "role_ref" in a else ""
    mid = (await x.read("member_ref", "member"))["id"] if "member_ref" in a else ""
    if n in {"role_assign", "role_unassign"}:
        if rid in {"1", "4"}:
            fail("builtin_role")
        path = x.base + f"/members/{mid}/roles/{rid}"
        role_body = {"channel": {"id": x.channel}} if rid == "5" else None
        return await x.empty("PUT" if n == "role_assign" else "DELETE", path, role_body)
    if n in {
        "role_permissions",
        "member_permissions",
        "role_permission_edit",
        "member_permission_edit",
    }:
        path = x.ch + (f"/roles/{rid}" if rid else f"/members/{mid}") + "/permissions"
        if n.endswith("_edit"):
            bit = "1" if a["permission"] == "view" else "4"
            return await x.empty("PUT", path, {a["change"]: bit})
        raw = await x.request("GET", path)
        check(
            isinstance(raw, dict)
            and raw.get("channel_id") == x.channel
            and raw.get("role_id" if rid else "user_id") == (rid or mid)
            and str(raw.get("permissions", "")).isdigit()
        )
        bits = int(raw["permissions"])
        return obs(
            {"view": bool(bits & 1), "manage_channel": bool(bits & 2), "speak": bool(bits & 4)}
        )
    if n in {
        "guild_member",
        "guild_remove_member",
        "guild_mute_member",
        "guild_mute_selected",
        "guild_mute_all",
    }:

        async def verify(mid: str) -> dict:
            data = await x.request("GET", x.base + "/members/" + mid)
            check(
                isinstance(data, dict)
                and isinstance(data.get("user"), dict)
                and data["user"].get("id") == mid
            )
            if n != "guild_member" and (
                data["user"].get("bot") is not False
                or not isinstance(data.get("roles"), list)
                or {"2", "4"}.intersection(data["roles"])
            ):
                fail("target_not_ordinary_member")
            return data

        if mid:
            member = await verify(mid)
            if n == "guild_member":
                return obs(
                    {
                        "name": str(member.get("nick") or member["user"].get("username") or "")[
                            :96
                        ],
                        "bot": member["user"].get("bot") is True,
                    }
                )
            if n == "guild_remove_member":
                return await x.empty(
                    "DELETE",
                    x.base + "/members/" + mid,
                    {"add_blacklist": False, "delete_history_msg_days": 0},
                )
            return await x.empty(
                "PATCH", x.base + "/members/" + mid + "/mute", {"mute_seconds": str(a["duration"])}
            )
        body: dict[str, Any] = {"mute_seconds": str(a["duration"])}
        if n == "guild_mute_all":
            return await x.empty("PATCH", x.base + "/mute", body)
        ids = []
        for ref in a["member_refs"]:
            native = (await x.read("", "member", value=ref))["id"]
            await verify(native)
            ids.append(native)
        body["user_ids"] = ids
        raw = await x.request("PATCH", x.base + "/mute", body)
        check(
            isinstance(raw, dict)
            and isinstance(raw.get("user_ids"), list)
            and set(raw["user_ids"]) == set(ids)
        )
        return ok("native_selected_mute")
    raise ChannelError(ChannelErrorKind.unsupported, "未映射的频道动作")
