"""Current guild window -> GG scopes/opaque references/receipt, without a real account."""

import json

import httpx
import pytest
from connectors.qqbot.guild_catalog import GUILD
from sqlalchemy import select

from ling.capabilities import qq_official
from ling.infra.db import session_scope
from ling.infra.models import Window
from tests.integration.test_qq_official_capabilities import bind, notify, perform, window
from tests.integration.test_qqbot_loop import APP_ID, CFG, _bind

pytestmark = pytest.mark.w0_web


@pytest.mark.asyncio
async def test_projected_guild_business_routes_and_native_receipts(logged_in):
    env = logged_in
    base = "/guilds/11"
    ch = "/channels/22"
    active = {"type": 0, "private_type": 0, "admin": True, "wrong_success": False}
    writes = []
    reached = set()
    channel = {"id": "22", "guild_id": "11", "name": "public"}
    me = {"id": "90", "bot": True}
    member = {"user": {"id": "55", "bot": False, "username": "member"}, "roles": []}
    role = {"id": "7", "name": "role"}
    thread = {
        "guild_id": "11",
        "channel_id": "22",
        "thread_info": {"thread_id": "thread1", "title": "title", "content": "content"},
    }
    schedule = {
        "id": "date1",
        "name": "date",
        "start_timestamp": "1750000000000",
        "end_timestamp": "1750000001000",
    }

    def handler(req):
        m, p = req.method, req.url.path
        b = json.loads(req.content or b"{}")
        if m != "GET":
            writes.append((m, p, b))

        def obj(v):
            return httpx.Response(200, json=v)

        def empty():
            return httpx.Response(200 if active["wrong_success"] else 204)

        if (m, p) == ("GET", ch):
            return obj(
                {
                    **channel,
                    "type": active["type"],
                    "private_type": active["private_type"],
                    "application_id": "1000050",
                }
            )
        if (m, p) == ("GET", "/channels/23"):
            return obj({"guild_id": "11", "id": "23", "private_type": 1})
        if (m, p) == ("GET", "/users/@me"):
            return obj(me)
        if (m, p) == ("GET", base + "/members/90"):
            return obj({"user": me, "roles": ["2"] if active["admin"] else []})
        if (m, p) == ("GET", base):
            return obj({"id": "11", "name": "guild"})
        if (m, p) == ("GET", base + "/channels"):
            return obj(
                [
                    channel,
                    {**channel, "id": "23", "private_type": 0},
                    {**channel, "id": "24", "private_type": 1},
                ]
            )
        if (m, p) == ("POST", base + "/channels"):
            return obj({"id": "70", "guild_id": "11", **b})
        if (m, p) == ("PATCH", ch):
            return obj({**channel, **b})
        if (m, p) == ("DELETE", ch):
            return obj({})
        if (m, p) == ("GET", base + "/message/setting"):
            return obj({"disable_push_msg": False, "channel_ids": ["secret"]})
        if (m, p) == ("GET", base + "/roles"):
            return obj({"guild_id": "11", "roles": [role]})
        if (p == base + "/roles" and m == "POST") or (p == base + "/roles/7" and m == "PATCH"):
            return obj({"role_id": "7", "role": {**role, **b}})
        if (m, p) == ("GET", base + "/members"):
            return obj([member] if req.url.params.get("after") == "0" else [])
        if (m, p) == ("GET", base + "/roles/7/members"):
            return obj({"data": [member], "next": "0"})
        if (m, p) == ("GET", base + "/members/55"):
            return obj(member)
        if m == "GET" and p.endswith("/permissions"):
            return obj({"channel_id": "22", "user_id": "55", "role_id": "7", "permissions": "5"})
        if (m, p) == ("PATCH", base + "/mute") and "user_ids" in b:
            return obj({"user_ids": b["user_ids"]})
        if (m, p) == ("GET", ch + "/online_nums"):
            return obj({"online_nums": 4})
        if p == ch + "/mic" and m in ("PUT", "DELETE"):
            return obj({})
        if (m, p) == ("GET", ch + "/pins"):
            return obj({"channel_id": "22", "guild_id": "11", "message_ids": ["m1"]})
        if (m, p) == ("GET", ch + "/threads"):
            return obj({"threads": [thread], "is_finish": 1})
        if (m, p) == ("GET", ch + "/threads/thread1"):
            return obj({"thread": thread})
        if (m, p) == ("PUT", ch + "/threads"):
            assert b["format"] == 1
            return obj({"task_id": "pending-123"})
        if (m, p) == ("GET", ch + "/schedules"):
            return obj([schedule])
        if (m, p) == ("GET", ch + "/schedules/date1"):
            return obj(schedule)
        if p.startswith(ch + "/schedules") and m in ("POST", "PATCH"):
            return obj({"id": "date1", **b["schedule"]})
        if p == ch + "/messages/m1/reactions/1/203":
            if m in ("PUT", "DELETE"):
                return httpx.Response(204)
            return obj(
                {
                    "users": [{"id": "55", "username": "member"}],
                    "is_end": "cookie" in req.url.params,
                    "cookie": "private/opaque+page",
                }
            )
        if (m, p) == ("POST", base + "/announces"):
            return obj({"guild_id": "11", **b})
        if (m, p) == ("DELETE", ch + "/messages/m1"):
            return obj({})
        if (m, p) == ("POST", "/users/@me/dms"):
            assert b == {"recipient_id": "55", "source_guild_id": "11"}
            return obj({"guild_id": "91", "channel_id": "92", "create_time": "123"})
        if (m, p) == ("POST", "/v2/generate_url_link"):
            return obj(
                {"data": {"url": f"https://qun.qq.com/qunpro/robot/qunshare?robot_appid={APP_ID}"}}
            )
        if (m, p) == ("POST", ch + "/messages"):
            return obj({"id": "auto-reply"})
        allowed = {
            ("DELETE", base + "/roles/7"),
            ("DELETE", base + "/members/55"),
            ("PUT", base + "/members/55/roles/7"),
            ("DELETE", base + "/members/55/roles/7"),
            ("PUT", ch + "/roles/7/permissions"),
            ("PUT", ch + "/members/55/permissions"),
            ("PATCH", base + "/members/55/mute"),
            ("PATCH", base + "/mute"),
            ("DELETE", ch + "/pins/m1"),
            ("DELETE", ch + "/threads/thread1"),
            ("DELETE", ch + "/schedules/date1"),
            ("DELETE", base + "/announces/m1"),
            ("DELETE", base + "/announces/all"),
        }
        assert (m, p) in allowed, (m, p)
        return empty()

    c = bind(
        env,
        handler,
        "guild_events",
        "guild_reactions",
        "guild_channel",
        *(g.scope for g in GUILD.values()),
    )
    ref = f"{CFG.instance_id}:group:guild.11.22"
    w = window(env, ref)

    async def go(n, status=None, **a):
        ret = await perform(c, w, n, a)
        assert ret["status"] == (status or ("succeeded" if GUILD[n].write else "observed")), (
            n,
            ret,
        )
        reached.add(n)
        return ret

    offered = {
        sp.tool_id
        for sp in qq_official.specs(
            channel="qqbot", grants=frozenset("qqbot_" + n for n in GUILD), window=w, connector=c
        )
    }
    assert offered == {"qqbot_" + n for n in GUILD}
    await go("guild_info")
    await go("guild_settings")
    channels = (await go("channel_list"))["data"]["items"]
    assert len(channels) == 2
    await go("channel_info", channel_ref="current")
    assert (await perform(c, w, "channel_info", {"channel_ref": channels[1]["channel_ref"]}))[
        "status"
    ] == "denied"
    await go("channel_create", name="new", channel_kind="audio")
    await go("channel_rename", channel_ref="current", name="rename")
    await go("channel_delete", channel_ref="current")
    rr = (await go("guild_roles"))["data"]["roles"][0]["role_ref"]
    await go("role_create", name="new")
    await go("role_rename", role_ref=rr, name="rename")
    page = (await go("guild_members", cursor="first"))["data"]
    mr = page["members"][0]["member_ref"]
    assert (await go("guild_members", cursor=page["next"]))["data"]["complete"]
    await go("role_members", role_ref=rr, cursor="first")
    await go("guild_member", member_ref=mr)
    here = {"channel_ref": "current"}
    for n in ("role_assign", "role_unassign"):
        await go(n, member_ref=mr, role_ref=rr, **here)
    for n, k in (("role", "role_ref"), ("member", "member_ref")):
        target = {k: rr if n == "role" else mr}
        assert (await go(n + "_permissions", **target, **here))["data"]["view"]
        await go(n + "_permission_edit", **target, **here, permission="speak", change="remove")
    await go("guild_dm_open", member_ref=mr)
    await go("role_delete", role_ref=rr)
    await go("guild_remove_member", member_ref=mr)
    await go("guild_mute_member", member_ref=mr, duration=30)
    await go("guild_mute_selected", member_refs=[mr], duration=0)
    await go("guild_mute_all", duration=0)
    async with session_scope() as db:
        assert (
            "55"
            in (
                await qq_official.describe_review_refs(
                    db, w, "s", {"member_refs": [mr]}, box=c._qq_ref_box
                )
            )["member_refs"]
        )
        other = window(env, f"{CFG.instance_id}:group:guild.12.22")
        assert (
            await qq_official.describe_review_refs(
                db, other, "s", {"member_refs": [mr]}, box=c._qq_ref_box
            )
        )["member_refs"].startswith("不可核准")
    before = len(writes)
    active["admin"] = False
    for args in ({"member_refs": [mr], "duration": 9}, {"member_refs": [mr, mr], "duration": 9}):
        assert (await perform(c, w, "guild_mute_selected", args))["status"] == "denied"
    assert before == len(writes)
    active["admin"] = True
    active["wrong_success"] = True
    assert (await perform(c, w, "role_delete", {"role_ref": rr}))["status"] == "unknown"
    active["wrong_success"] = False
    pin = (await go("pins", **here))["data"]["pins"][0]
    await go("unpin", **here, pin_ref=pin)
    active["type"] = 2
    await go("mic_join", **here)
    await go("mic_leave", **here)
    await go("channel_online", **here)
    active["type"] = 10007
    tr = (await go("forum_threads", **here))["data"]["threads"][0]["thread_ref"]
    assert (await go("forum_read", **here, thread_ref=tr))["data"]["threads"][0][
        "text"
    ] == "content"
    await go("forum_publish", status="submitted", **here, title="title", text="text")
    await go("forum_delete", **here, thread_ref=tr)
    active["type"] = 10006
    sr = (await go("schedules", **here))["data"]["schedules"][0]["schedule_ref"]
    await go("schedule", **here, schedule_ref=sr)
    times = {"name": "date2", "start_ms": 1750000000000, "end_ms": 1750000001000}
    await go("schedule_create", **here, **times)
    await go("schedule_edit", **here, **times, schedule_ref=sr)
    await go("schedule_delete", **here, schedule_ref=sr)
    await go("share_link")
    # Real signed inbound edge, no content pasted or fabricated in the table.
    active["type"] = 0
    await _bind(env, openid="guilduser.55")
    data = {
        "id": "m1",
        "guild_id": "11",
        "channel_id": "22",
        "author": {"id": "55"},
        "content": "synthetic",
    }
    await notify(env, "AT_MESSAGE_CREATE", data, "native-in-1")
    async with session_scope() as db:
        row = await db.scalar(select(Window).where(Window.connector_window_ref == ref))
    assert row
    w = row
    native = next(
        x["ref"]
        for x in (await perform(c, w, "objects", {}))["data"]["items"]
        if x["kind"] == "guild_msg"
    )
    active["private_type"] = 1
    before = len(writes)
    assert (await perform(c, w, "guild_announcement", {"handle": native}))[
        "status"
    ] == "denied" and before == len(writes)
    active["private_type"] = 0
    ann = (await go("guild_announcement", handle=native))["evidence_ref"]
    await go("guild_announcement_remove", announcement_ref=ann)
    await go(
        "guild_recommend",
        audience="welcome",
        channel_refs=[channels[0]["channel_ref"]],
        introductions=["intro"],
    )
    await go("guild_announcements_clear")
    for action in ("guild_react", "guild_unreact"):
        assert (await perform(c, w, action, {"handle": native, "emoji": "203"}))[
            "status"
        ] == "succeeded"
    first = (
        await perform(c, w, "guild_reactors", {"handle": native, "emoji": "203", "cursor": "first"})
    )["data"]
    assert not first["complete"] and "private/opaque" not in str(first)
    again = (
        await perform(
            c, w, "guild_reactors", {"handle": native, "emoji": "203", "cursor": first["next"]}
        )
    )["data"]
    assert again["complete"]
    await go("guild_recall_source", handle=native)
    before = len(writes)
    assert (await perform(c, w, "guild_announcement", {"handle": native}))[
        "status"
    ] == "denied" and len(writes) == before
    assert reached == set(GUILD)
    assert not any(p.startswith("/v2/groups/") for _, p, _ in writes)


async def test_guild_event_audience_and_real_transport(logged_in):
    from .test_qqbot_loop import _post

    env = logged_in
    c = bind(env, lambda req: pytest.fail("no network needed"), "guild_events", "guild_channel")
    here = window(env, f"{CFG.instance_id}:group:guild.11.22")
    other = window(env, f"{CFG.instance_id}:group:guild.11.33")
    body = {
        "op": 0,
        "t": "CHANNEL_UPDATE",
        "id": "source",
        "d": {"id": "22", "guild_id": "11", "name": "private-name"},
    }
    r = await _post(
        env,
        json.dumps(body).encode(),
        headers={"X-Signature-Ed25519": "00" * 64, "X-Signature-Timestamp": "1"},
    )
    assert r.status_code in (401, 403)
    assert (await perform(c, here, "guild_events", {}))["data"] == {"events": []}
    assert (await notify(env, "CHANNEL_UPDATE", body["d"], "src"))["accepted"]
    assert (await notify(env, "GUILD_UPDATE", {"id": "11"}, "wide"))["accepted"]
    assert (await perform(c, here, "guild_events", {}))["data"] == {
        "events": ["CHANNEL_UPDATE", "GUILD_UPDATE"]
    }
    assert (await perform(c, other, "guild_events", {}))["data"] == {"events": ["GUILD_UPDATE"]}


async def test_signed_full_guild_message_and_withdrawal_are_not_a_mention(logged_in):
    env = logged_in
    from ling.ports.channel import ChannelError

    data = {
        "id": "scoped-original",
        "guild_id": "11",
        "channel_id": "22",
        "author": {"id": "55"},
        "content": "ordinary",
    }
    c = bind(env, lambda _: httpx.Response(200, json={"id": "local-response"}), "guild_channel")
    with pytest.raises(ChannelError):
        c.normalize_inbound({"op": 0, "t": "MESSAGE_CREATE", "d": data})
    c = bind(
        env,
        lambda _: httpx.Response(200, json={"id": "local-response"}),
        "guild_channel",
        "guild_full_messages",
    )
    full = c.normalize_inbound({"op": 0, "t": "MESSAGE_CREATE", "d": data})
    assert not full.mentions_actor and full.window_ref == f"{CFG.instance_id}:group:guild.11.22"
    await _bind(env, openid="guilduser.55")
    assert (await notify(env, "MESSAGE_CREATE", data, "receive"))["accepted"]
    async with session_scope() as db:
        w = await db.scalar(select(Window).where(Window.connector_window_ref == full.window_ref))
        assert w

    def contains(rows):
        return any(r["kind"] == "guild_msg" for r in rows["data"]["items"])

    assert contains(await perform(c, w, "objects", {}))
    assert (
        await notify(
            env, "MESSAGE_DELETE", {"message": {**data, "channel_id": "99"}}, "wrong-channel"
        )
    )["status"] == "unmatched"
    assert contains(await perform(c, w, "objects", {}))
    assert (await notify(env, "MESSAGE_DELETE", {"message": data}, "withdraw"))[
        "status"
    ] == "retracted"
    assert not contains(await perform(c, w, "objects", {}))
