"""Exercise SnowLuma's projected actions against an in-memory OneBot HTTP transport."""

import json

import pytest

from ling.capabilities import qq_snowluma
from ling.capabilities.qq_catalog import (
    capability_specs,
    current_role_for_projection,
    observe_version,
)
from ling.infra.models import ConnectorInstance, IdempotencyKey, Message, MessageAttachment, Window
from ling.infra.platform_messages import ONEBOT_VIEW_SOURCE_SCOPE, PLATFORM_MESSAGE_ID_SCOPE
from tests.integration import test_qq_capability_execution as qq_http

setup = qq_http.setup
IMAGE = "https://gchat.qpic.cn/example.png"
SOURCE = "msg_snowluma"


@pytest.fixture
async def snow(setup):
    _, c, _, res, w, _, _ = setup
    res["get_version_info"] = {
        "app_name": "SnowLuma",
        "protocol_version": "v11",
        "app_version": "2.4.2-node",
    }
    assert await observe_version(c, stable_instance=w.origin_instance_id) == qq_snowluma.VERSION
    return setup


async def projected(c, w, *names):
    grants = frozenset(names)
    role = await current_role_for_projection(c, w, grants)
    specs = capability_specs(
        channel="onebot", grants=grants, window=w, connector=c, group_role=role
    )
    return {spec.tool_id: spec.input_schema for spec in specs}


def as_group(w):
    w.visibility = "group_scope"
    w.connector_window_ref = "onebot-test:group:33333"


async def witnessed(snow, kind="image"):
    """A signed message ID plus the two bindings used by the actual viewport."""
    _, c, _, _, w, _, tx = snow
    async with tx() as db:
        db.add(
            ConnectorInstance(
                scope="onebot", instance_id=w.origin_instance_id, display_name="example"
            )
        )
        await db.flush()
        db.add(
            Window(
                id=w.id,
                actor_id=w.actor_id,
                persona_id="p",
                subject_id=w.subject_id,
                title="example",
                channel=w.channel,
                visibility=w.visibility,
                origin_scope=w.origin_scope,
                origin_status=w.origin_status,
                origin_instance_id=w.origin_instance_id,
                connector_window_ref=w.connector_window_ref,
                platform_account_ref=w.platform_account_ref,
            )
        )
        await db.flush()
        db.add(
            Message(
                id=SOURCE,
                window_id=w.id,
                role="user",
                sender_subject_id=w.subject_id,
                text="https://www.bilibili.com/video/example",
                state="completed",
                sequence=1,
            )
        )
        await db.flush()
        resource = {"url": IMAGE} if kind == "image" else {"element_id": "128077"}
        db.add_all(
            [
                IdempotencyKey(
                    id="message", key=SOURCE, scope=PLATFORM_MESSAGE_ID_SCOPE, result_ref="-456"
                ),
                IdempotencyKey(
                    id="view",
                    key=SOURCE,
                    scope=ONEBOT_VIEW_SOURCE_SCOPE,
                    result_ref="11111:-456::22222",
                ),
                MessageAttachment(
                    id="example",
                    message_id=SOURCE,
                    actor_id=w.actor_id,
                    window_id=w.id,
                    ordinal=0,
                    kind=kind,
                    platform_ref={"instance": c.instance_id, "receiver": "11111", **resource},
                ),
            ]
        )


async def test_snowluma_private_profile_changes_require_matching_account_readback(snow):
    run, c, calls, res, w, _, _ = snow
    specs = await projected(
        c,
        w,
        "qq_set_qq_profile",
        "qq_set_self_longnick",
        "qq_set_qq_avatar",
        "qq_set_group_admin",
        "qq_set_msg_emoji_like",
        "qq_get_recent_contact",
    )
    assert set(specs) == {
        "qq_set_qq_profile",
        "qq_set_self_longnick",
        "qq_set_qq_avatar",
        "qq_set_group_admin",
    }
    assert (await run("qq_set_group_admin", {"enable": True}))["status"] == "denied"
    assert not any(action == "set_group_admin" for action, _ in calls)
    assert set(specs["qq_set_qq_profile"]["properties"]) == {"nickname", "personal_note", "sex"}
    assert set(specs["qq_set_qq_avatar"]["properties"]) == {"resource_ref", "ordinal"}
    res["set_qq_profile"] = None
    res["get_stranger_info"] = {"user_id": 11111, "nickname": "青禾", "long_nick": "看书中"}
    assert (await run("qq_set_qq_profile", {}))["status"] == "denied"
    actual = await run("qq_set_qq_profile", {"nickname": "青禾"})
    assert actual["status"] == "succeeded" and actual["evidence_type"] == "native_state_readback"
    assert [p for a, p in calls if a == "set_qq_profile"] == [{"nickname": "青禾"}]
    assert ("get_stranger_info", {"user_id": 11111}) in calls
    res["set_self_longnick"] = {}
    args = {"longNick": "看书中"}
    assert (await run("qq_set_self_longnick", args))["status"] == "succeeded"
    res["get_stranger_info"]["user_id"] = 99999
    assert (await run("qq_set_self_longnick", args))["status"] == "submitted"
    res["set_self_longnick"] = None
    assert (await run("qq_set_self_longnick", args))["status"] == "unknown"
    assert [p for a, p in calls if a == "set_self_longnick"] == [args] * 3


async def test_snowluma_private_likes_use_friend_handles_and_only_return_counts(snow):
    run, c, calls, res, w, _, _ = snow
    names = {"qq_get_profile_like", "qq_send_like", "qq_get_friend_list"}
    assert (await projected(c, w, *names)).keys() == names
    res["get_friend_list"] = [{"user_id": 44444, "nickname": "小舟", "remark": "同学"}]
    friend = (await run("qq_get_friend_list", {}))["data"][0]["user_id_ref"]
    res["send_like"] = None
    assert (await run("qq_send_like", {"person_ref": friend, "times": 3}))["status"] == "submitted"
    assert (await run("qq_send_like", {"times": 1}))["status"] == "submitted"
    assert (await run("qq_send_like", {"user_id": 44444}))["status"] == "denied"
    assert (await run("qq_send_like", {"times": 11}))["status"] == "denied"
    assert [p for a, p in calls if a == "send_like"] == [
        {"user_id": 44444, "times": 3},
        {"user_id": 22222, "times": 1},
    ]
    res["get_profile_like"] = {
        "uid": "u_private",
        "time": 0,
        "favoriteInfo": {"total_count": 12, "today_count": 2},
        "voteInfo": {"total_count": 65, "new_count": 1, "userInfos": [{"uid": "never-return"}]},
    }
    actual = await run("qq_get_profile_like", {"person_ref": friend, "count": 10, "start": 0})
    assert actual["status"] == "observed"
    assert actual["data"] == {
        "favoriteInfo": {"total_count": 12, "today_count": 2},
        "voteInfo": {"total_count": 65, "new_count": 1},
    }
    assert (await run("qq_get_profile_like", {}))["status"] == "observed"
    assert [p for a, p in calls if a == "get_profile_like"] == [
        {"user_id": 44444, "count": 10, "start": 0},
        {},
    ]
    res["get_profile_like"] = {"voteInfo": {"total_count": -1}}
    assert (await run("qq_get_profile_like", {}))["status"] == "unknown"
    as_group(w)
    assert "qq_get_profile_like" not in await projected(c, w, *names)
    assert (await run("qq_get_profile_like", {}))["status"] == "denied"
    assert (await run("qq_send_like", {"person_ref": friend}))["status"] == "denied"
    assert sum(a == "send_like" for a, _ in calls) == 2


async def test_snowluma_avatar_requires_witness_and_current_window(snow):
    run, c, calls, res, w, _, _ = snow
    await witnessed(snow)
    res["set_qq_avatar"] = None
    args = {"resource_ref": SOURCE}
    assert (await run("qq_set_qq_avatar", args))["status"] == "submitted"
    assert (await run("qq_set_qq_avatar", {"resource_ref": IMAGE}))["status"] == "denied"
    w.id = "other"
    assert (await run("qq_set_qq_avatar", args))["status"] == "denied"
    w.archived = True
    assert not await projected(c, w, "qq_set_qq_avatar")
    assert (await run("qq_set_qq_avatar", args))["status"] == "denied"
    assert [p for a, p in calls if a == "set_qq_avatar"] == [{"file": IMAGE}]


async def test_snowluma_group_card_checks_role_and_reads_back_specific_member(snow):
    run, c, calls, res, w, _, _ = snow
    as_group(w)
    actor = {"group_id": 33333, "user_id": 11111, "nickname": "青禾", "role": "member"}
    other = {
        "group_id": 33333,
        "user_id": 22222,
        "nickname": "小舟",
        "role": "member",
        "card": "新名片",
    }
    res["get_group_member_info"] = lambda p: actor if int(p["user_id"]) == 11111 else other
    res["get_group_member_list"] = [actor, other]
    names = {
        "qq_set_group_card",
        "qq_set_group_name",
        "qq_set_group_portrait",
        "qq_get_group_member_list",
    }
    assert set(await projected(c, w, *names)) == {"qq_set_group_card", "qq_get_group_member_list"}
    members = (await run("qq_get_group_member_list", {}))["data"]
    args = {"person_ref": members[1]["user_id_ref"], "card": "新名片"}
    res["set_group_card"] = None
    assert (await run("qq_set_group_card", args))["status"] == "denied"
    actor["role"] = "admin"
    assert set(await projected(c, w, *names)) == names
    assert (await run("qq_set_group_card", args))["status"] == "succeeded"
    assert calls[-1] == ("get_login_info", {})
    assert calls[-2][0] == "get_group_member_info" and int(calls[-2][1]["user_id"]) == 22222
    other["group_id"] = 55555
    assert (await run("qq_set_group_card", args))["status"] == "submitted"
    assert [p for a, p in calls if a == "set_group_card"] == [
        {"group_id": 33333, "user_id": 22222, "card": "新名片"}
    ] * 2
    res["set_group_name"] = None
    res["get_group_info"] = {"group_id": 33333, "group_name": "读书会"}
    assert (await run("qq_set_group_name", {"group_name": "读书会"}))["status"] == "succeeded"
    assert ("set_group_name", {"group_id": 33333, "group_name": "读书会"}) in calls
    assert ("get_group_info", {"group_id": 33333, "no_cache": True}) in calls
    await witnessed(snow)
    res["set_group_portrait"] = None
    assert (await run("qq_set_group_portrait", {"resource_ref": SOURCE}))["status"] == "submitted"
    assert calls[-1] == ("set_group_portrait", {"group_id": 33333, "file": IMAGE})


async def test_snowluma_group_only_reactions_and_signed_message_pagination(snow):
    run, c, calls, res, w, _, _ = snow
    names = {"qq_set_msg_emoji_like", "qq_get_emoji_likes", "qq_get_group_msg_history"}
    args = {"message_ref": SOURCE, "emoji_ref": SOURCE}
    assert not await projected(c, w, *names)
    assert (await run("qq_set_msg_emoji_like", args))["status"] == "unsupported"
    as_group(w)
    await witnessed(snow, "emoji")
    specs = await projected(c, w, *names)
    assert specs.keys() == names
    assert "message_ref" in specs["qq_get_group_msg_history"]["properties"]
    res["set_msg_emoji_like"] = None
    assert (await run("qq_set_msg_emoji_like", args | {"set": False}))["status"] == "submitted"
    assert [p for a, p in calls if a == "set_msg_emoji_like"] == [
        {"message_id": -456, "emoji_id": "128077", "set": False}
    ]
    res["get_emoji_likes"] = {"emoji_like_list": [{"user_id": "22222", "nick_name": ""}]}
    actual = await run("qq_get_emoji_likes", args)
    assert (
        actual["status"] == "observed"
        and actual["data"]["emoji_like_list"][0]["user_id"] == "22222"
    )
    res["get_group_msg_history"] = {
        "messages": [{"group_id": 33333, "message_id": -456, "user_id": 22222}]
    }
    actual = await run("qq_get_group_msg_history", {"message_ref": SOURCE, "count": 2})
    assert actual["status"] == "observed" and actual["data"]["messages"][0]["message_ref"] == SOURCE
    assert ("get_group_msg_history", {"group_id": 33333, "message_id": -456, "count": 2}) in calls
    res["get_group_msg_history"]["messages"][0]["group_id"] = 55555
    assert (await run("qq_get_group_msg_history", {}))["status"] == "unknown"


async def test_snowluma_card_generation_and_sending_are_separate(snow):
    run, c, calls, res, w, _, _ = snow
    await witnessed(snow)
    names = {"qq_send_ark_share", "qq_get_mini_app_ark", "qq_messages_send_attachment"}
    assert set(await projected(c, w, *names)) == names
    card = {"app": "com.tencent.contact.lua", "meta": {}}
    res["send_ark_share"] = {"arkMsg": json.dumps(card)}
    actual = await run("qq_send_ark_share", {})
    assert actual["status"] == "observed" and "arkMsg" not in str(actual)
    contact = actual["data"]["card_ref"]
    mini = {"app": "com.tencent.miniapp_01", "miniappShareOrigin": 3, "miniappOpenRefer": "10002"}
    res["get_mini_app_ark"] = {"data": mini}
    actual = await run("qq_get_mini_app_ark", {"card_ref": SOURCE})
    assert actual["status"] == "observed"
    assert (
        "get_mini_app_ark",
        {
            "type": "bili",
            "title": "www.bilibili.com",
            "desc": "",
            "picUrl": "",
            "jumpUrl": "https://www.bilibili.com/video/example",
        },
    ) in calls
    assert all(a != "send_msg" for a, _ in calls)
    for i, (ref, expected) in enumerate(((contact, card), (actual["data"]["card_ref"], mini))):
        res["send_msg"] = {"message_id": -100 - i}
        result = await run(
            "qq_messages_send_attachment", {"modality": "card", "resource_ref": ref}, f"card-{i}"
        )
        assert result["status"] == "succeeded"
        assert calls[-1] == ("get_login_info", {})
        action, payload = calls[-2]
        assert action == "send_msg" and payload["user_id"] == 22222
        segment = payload["message"][0]
        assert segment["type"] == "json" and json.loads(segment["data"]["data"]) == expected
    res["send_ark_share"] = {"arkMsg": "not a card"}
    assert (await run("qq_send_ark_share", {}))["status"] == "unknown"


async def test_snowluma_signed_forward_malformed_ack_and_version_rotation(snow):
    run, c, calls, res, w, _, _ = snow
    await witnessed(snow)
    res["send_forward_msg"] = {"message_id": -999, "forward_id": "example", "res_id": "example"}
    res["get_forward_msg"] = {"messages": [{"message_id": 0, "message": []}]}
    actual = await run("qq_send_forward_msg", {"source_message_refs": [SOURCE]})
    assert actual["status"] == "submitted" and actual["data"]["verified_items"] == 0
    assert (
        "send_forward_msg",
        {"user_id": 22222, "message": [{"type": "node", "data": {"id": "-456"}}]},
    ) in calls
    assert ("get_forward_msg", {"id": "example"}) in calls
    for i, receipt in enumerate(
        (None, {}, {"message_id": 0}, {"message_id": False}, {"message_id": "-456"})
    ):
        res["send_msg"] = receipt
        assert (await run("qq_send_msg", {"text": "消息"}, f"send-{i}"))["status"] == "unknown"
    res["get_version_info"]["app_version"] = "2.4.3-node"
    assert (await run("qq_send_msg", {"text": "消息"}))["status"] == "unsupported"
    assert not await projected(c, w, "qq_send_msg")
    assert sum(a == "send_msg" for a, _ in calls) == 5
