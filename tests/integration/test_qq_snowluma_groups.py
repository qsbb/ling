"""Group permissions, message-bound actions and observed effects on the SnowLuma wire."""

from ling.infra.models import Message, utcnow
from tests.integration.test_qq_snowluma_execution import (
    SOURCE,
    as_group,
    projected,
    witnessed,
)
from tests.integration.test_qq_snowluma_execution import (
    setup as setup,
)
from tests.integration.test_qq_snowluma_execution import (
    snow as snow,
)

ACTOR = {"user_id": 11111, "group_id": 33333, "role": "owner", "nickname": "青禾"}
MEMBER = {"user_id": 22222, "group_id": 33333, "role": "admin", "nickname": "小舟"}
SETTINGS = {
    "add_type": 0,
    "group_answer": "不展示验证答案",
    "group_question": "不展示验证问题",
    "member_invite_policy": "require_approval",
    "new_member_history_visible": False,
    "no_finger_open": 0,
    "no_code_finger_open": 1,
    "robot_member_switch": 1,
    "robot_member_examine": 0,
    "allow_member_upload_album": True,
    "allow_member_temporary_session": False,
    "allow_member_create_group": False,
}


async def test_group_permissions_require_matching_members_limits_and_live_owner(snow):
    run, c, calls, res, w, *_ = snow
    as_group(w)
    me = dict(ACTOR)
    permissions = {
        "user_id": 22222,
        "group_id": 33333,
        "kick_member": True,
        "kick_member_per_day": 10,
        "recall_member_message": False,
        "receive_verify": None,
    }
    res.update(
        get_group_member_info=me,
        get_group_member_list=[me, MEMBER],
        get_group_admin_permissions=permissions,
        set_group_admin_permissions=None,
        set_group_admin_receive_verify=None,
    )
    members = (await run("qq_get_group_member_list", {}))["data"]
    person = {"person_ref": members[1]["user_id_ref"]}
    names = {
        "qq_set_group_admin_permissions",
        "qq_get_group_admin_permissions",
        "qq_set_group_admin_receive_verify",
    }
    me["role"] = "member"
    assert not await projected(c, w, *names)
    assert (await run("qq_get_group_admin_permissions", person))["status"] == "denied"
    me["role"] = "admin"
    assert set(await projected(c, w, *names)) == {"qq_get_group_admin_permissions"}
    privileges = (await run("qq_get_group_admin_permissions", person))["data"]
    assert privileges["receive_verify"] is None and privileges["kick_member_per_day"] == 10
    me["role"] = "owner"
    assert set(await projected(c, w, *names)) == names
    for invalid in (
        {},
        {"kick_member": True},
        {"kick_member_per_day": 10},
        {"kick_member": False, "kick_member_per_day": 10},
        {"kick_member": True, "kick_member_per_day": 15},
    ):
        assert (await run("qq_set_group_admin_permissions", person | invalid))["status"] == "denied"
    p = person | {"kick_member": True, "kick_member_per_day": 10}
    assert (await run("qq_set_group_admin_permissions", p))["status"] == "succeeded"
    assert [v for k, v in calls if k == "set_group_admin_permissions"] == [
        {"group_id": 33333, "user_id": 22222, "kick_member": True, "kick_member_per_day": 10}
    ]
    assert (await run("qq_set_group_admin_receive_verify", person | {"enable": False}))[
        "status"
    ] == "submitted"
    permissions["receive_verify"] = False
    assert (await run("qq_set_group_admin_receive_verify", person | {"enable": False}))[
        "status"
    ] == "succeeded"
    permissions["user_id"] = 11111
    assert (await run("qq_get_group_admin_permissions", person))["status"] == "unknown"
    assert (await run("qq_set_group_admin_permissions", p))["status"] == "submitted"
    me["role"] = "member"
    assert (await run("qq_set_group_admin_permissions", p))["status"] == "denied"
    assert sum(k == "set_group_admin_permissions" for k, _ in calls) == 2


async def test_settings_readback_honors_and_notice_options(snow):
    run, c, calls, res, w, *_ = snow
    as_group(w)
    res.update(
        get_group_member_info=ACTOR,
        get_group_admin_settings=SETTINGS,
        set_group_whole_ban=None,
        get_group_info={"group_id": 33333, "group_name": "读书会", "group_all_shut": -1},
        _send_group_notice=None,
        _get_group_notice=[{"notice_id": "example", "message": {"text": "明天见"}}],
        _del_group_notice=None,
        get_group_honor_info={
            "group_id": 33333,
            "current_talkative": MEMBER,
            "talkative_list": [MEMBER],
            "performer_list": [],
            "legend_list": [],
            "emotion_list": [],
            "strong_newbie_list": [],
        },
    )
    settings = (await run("qq_get_group_admin_settings", {}))["data"]
    assert "不展示" not in str(settings) and settings["member_invite_policy"] == "require_approval"
    for action, option in [
        ("set_group_add_option", {"add_type": 0}),
        ("set_group_search", {"no_finger_open": 0}),
        ("set_group_robot_add_option", {"robot_member_switch": 1}),
        ("set_group_member_invite_policy", {"policy": "require_approval"}),
        ("set_group_new_member_history_visibility", {"visible": False}),
        ("set_group_member_permissions", {"allow_member_upload_album": True}),
        ("set_group_whole_ban", {"enable": True}),
    ]:
        res[action] = None
        assert (await run("qq_" + action, {}))["status"] == "denied"
        response = await run("qq_" + action, option)
        assert response["status"] == "succeeded", (action, response)
        assert (action, option | {"group_id": 33333}) in calls
    assert (await run("qq_set_group_whole_ban", {"enable": False}))["status"] == "submitted"
    assert (await run("qq_get_group_honor_info", {}))["data"]["current_talkative"] == "小舟"
    announcement = {
        "content": "明天见",
        "send_to_new_members": True,
        "popup": True,
        "pinned": True,
        "confirm_required": False,
    }
    assert (await run("qq_send_group_notice", announcement))["status"] == "submitted"
    assert (
        "_send_group_notice",
        {
            "group_id": 33333,
            "content": "明天见",
            "tip_window_type": 0,
            "pinned": 1,
            "send_to_new_members": True,
            "confirm_required": 0,
        },
    ) in calls
    notice = (await run("qq_get_group_notice", {}))["data"][0]
    res["_get_group_notice"] = []
    assert (await run("qq_del_group_notice", {"notice_ref": notice["notice_id_ref"]}))[
        "status"
    ] == "succeeded"
    assert ("_del_group_notice", {"group_id": 33333, "notice_id": "example"}) in calls


async def test_group_todo_essence_and_read_mark_use_current_visible_original(snow):
    run, c, calls, res, w, _, tx = snow
    actions = {
        "qq_set_group_todo",
        "qq_complete_group_todo",
        "qq_cancel_group_todo",
        "qq_get_group_todo_list",
        "qq_get_essence_msg_list",
        "qq_set_essence_msg",
        "qq_delete_essence_msg",
        "qq_mark_group_msg_as_read",
    }
    assert not await projected(c, w, *actions)
    as_group(w)
    await witnessed(snow)
    listing = [
        {"message_id": -456, "text": "不采信回包中的正文"},
        {"message_id": -457, "text": "不可见历史"},
    ]
    res.update(
        get_group_member_info=ACTOR,
        get_group_todo_list=listing,
        get_essence_msg_list=listing,
        set_group_todo=None,
        complete_group_todo=None,
        cancel_group_todo=None,
        set_essence_msg=None,
        delete_essence_msg=None,
        mark_group_msg_as_read=None,
        mark_msg_as_read=None,
    )
    assert set(await projected(c, w, *actions)) == actions
    ref = {"message_ref": SOURCE}
    for name in ("get_group_todo_list", "get_essence_msg_list"):
        returned = await run("qq_" + name, {})
        assert returned["data"]["incomplete"]
        assert [m["message_ref"] for m in returned["data"]["messages"]] == [SOURCE]
        assert "不采信" not in str(returned) and "不可见历史" not in str(returned)
    for name in ("set_group_todo", "set_essence_msg"):
        assert (await run("qq_" + name, ref))["status"] == "succeeded"
    res["get_essence_msg_list"] = []
    assert (await run("qq_delete_essence_msg", ref))["status"] == "succeeded"
    for name in (
        "complete_group_todo",
        "cancel_group_todo",
        "mark_group_msg_as_read",
        "mark_msg_as_read",
    ):
        assert (await run("qq_" + name, ref))["status"] == "submitted"
        assert (
            name,
            {"message_id": -456, "target_id" if name == "mark_msg_as_read" else "group_id": 33333},
        ) in calls
    async with tx() as db:
        (await db.get_one(Message, SOURCE)).memory_hidden_at = utcnow()
    assert (await run("qq_get_group_todo_list", {}))["data"]["messages"] == []
    assert (await run("qq_set_group_todo", ref))["status"] == "denied"
    assert sum(k == "set_group_todo" for k, _ in calls) == 1


async def test_leave_does_not_offer_dissolve_and_private_can_choose_exact_group(snow):
    run, c, calls, res, w, *_ = snow
    res.update(
        get_group_list=[{"group_id": 33333, "group_name": "示例群"}],
        set_group_leave=None,
        get_group_tags={"tags": [{"id": 100, "type": 1, "name": "阅读"}]},
        add_group_tag=None,
        delete_group_tag=None,
    )
    assert set(await projected(c, w, "qq_membership_leave", "qq_membership_dissolve")) == {
        "qq_membership_leave"
    }
    ref = {"group_ref": (await run("qq_get_group_list", {}))["data"][0]["group_id_ref"]}
    assert (await run("qq_membership_dissolve", ref))["status"] == "unsupported"
    res["get_group_list"] = []
    assert (await run("qq_membership_leave", ref))["status"] == "succeeded"
    assert [p for a, p in calls if a == "set_group_leave"] == [{"group_id": 33333}]
    tag = {"group_class": 1, "name": "阅读"}
    assert (await run("qq_add_group_tag", tag))["status"] == "succeeded"
    assert (await run("qq_get_group_tags", {"group_class": 1}))["data"]["tags"][0]["name"] == "阅读"
    res["get_group_tags"] = {"tags": []}
    assert (await run("qq_delete_group_tag", tag))["status"] == "succeeded"


async def test_kick_checks_every_group_member_and_keeps_acknowledgement_distinct(snow):
    run, _, calls, res, w, *_ = snow
    as_group(w)
    res.update(
        get_group_member_info=ACTOR,
        get_group_member_list=[ACTOR, MEMBER, MEMBER | {"user_id": 44444}],
        set_group_kick_members=None,
    )
    members = (await run("qq_get_group_member_list", {}))["data"]
    args = {
        "people_refs": [item["user_id_ref"] for item in members[1:]],
        "reject_add_request": False,
    }
    w.connector_window_ref = "onebot-test:group:44444"
    assert (await run("qq_set_group_kick_members", args))["status"] == "denied"
    w.connector_window_ref = "onebot-test:group:33333"
    res["get_group_member_list"] = [ACTOR, MEMBER]
    assert (await run("qq_set_group_kick_members", args))["status"] == "submitted"
    assert [p for action, p in calls if action == "set_group_kick_members"] == [
        {"user_id": [22222, 44444], "group_id": 33333, "reject_add_request": False}
    ]
