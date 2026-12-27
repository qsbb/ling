"""Offline SnowLuma 2.4.2 OneBot contracts. No platform session or database."""

from __future__ import annotations

import json
from copy import deepcopy

import pytest

from ling.capabilities import qq_snowluma as sl
from ling.capabilities.qq_catalog import lock
from ling.capabilities.qq_params import ALIASES, NON_BUSINESS, plan_schema, valid, wire
from ling.capabilities.qq_qzone import SL_TYPES
from ling.capabilities.qq_state import ScopeError

VERSION_DATA = {"app_name": "SnowLuma", "app_version": "2.4.2-node", "protocol_version": "v11"}
USER = {"user_id": "12345"}
GROUP = {"group_id": "23456"}
MEMBER = USER | GROUP
MESSAGE = {"message_id": "-456"}
IMAGE = {"file": "https://gchat.qpic.cn/example.png"}
REACTION = MESSAGE | {"emoji_id": "128077"}
TEXT = {"type": "text", "data": {"text": "早上好"}}
REPLY = {"type": "reply", "data": {"id": "-456"}}
NODE = {"type": "node", "data": {"id": "-456", "nickname": "", "content": []}}
SENT = {"message_id": -567}
EVENT = {"message_id": -456, "real_id": -456, "user_id": 12345, "message": [TEXT]}
FORWARD_EVENT = EVENT | {
    "self_id": 56789,
    "time": 10,
    "message_id": 0,
    "message_seq": 0,
    "real_id": 0,
    "message_type": "private",
    "sender": {"user_id": 12345},
    "raw_message": "早上好",
    "font": 0,
    "sub_type": "friend",
    "message_format": "array",
    "post_type": "message",
}
GROUP_EVENT = EVENT | {"group_id": 23456}
GROUP_INFO = {
    "group_id": 23456,
    "group_name": "示例小组",
    "group_remark": "",
    "member_count": 2,
    "max_member_count": 20,
    "group_all_shut": 0,
}
NOTICE = {
    "notice_id": "a",
    "sender_id": 12345,
    "publish_time": 10,
    "settings": None,
    "message": {"text": "公告", "image": [], "images": []},
    "read_num": 2,
    "type": 1,
    "pinned": 0,
    "send_to_new_members": False,
}
FRIEND = {"user_id": 12345, "nickname": "阿友", "remark": "同学"}
MEMBER_INFO = FRIEND | {"group_id": 23456, "role": "member"}
PROFILE_LIKES = {
    "uid": "u_example",
    "time": 0,
    "favoriteInfo": {"total_count": 0, "today_count": 0},
    "voteInfo": {"total_count": 19, "new_count": 2},
}
APP = {
    "type": "bili",
    "jumpUrl": "https://www.bilibili.com/video/example",
    "title": "示例",
    "desc": "",
    "picUrl": "",
}
APP_RESULT = {
    "data": {"app": "com.tencent.miniapp_01", "miniappShareOrigin": 3, "miniappOpenRefer": "10002"}
}
BUTTON = GROUP | {
    "bot_appid": "56789",
    "msg_seq": "445",
    "button_id": "example",
    "callback_data": "ok",
}
HISTORY = MESSAGE | {"disable_get_url": True, "count": 20}
QUOTA = {"can_at_all": False, "remain_at_all_count_for_group": 0, "remain_at_all_count_for_uin": 0}

# Resolved Ling fields and the native data portion of a successful envelope.
ALBUM = GROUP | {"album_id": "album"}
PHOTO = ALBUM | {"lloc": "photo"}
AI = GROUP | {"character": "v1", "text": "读书时间"}
FILESET = {"fileset_id": "set"}
FLASH_ITEM = FILESET | {"file_name": "图.png", "file_id": "f", "size": 2}
FLASH_URL = "https://multimedia.qfile.qq.com/download?fileid=f"
TAG = "1" * 32
NAME = f"ling_{TAG}.bin"
STREAM_RECEIPT = {"content_sha256": "a" * 64, "file_size": 10}
EXAMPLES = {
    "upload_file_stream": (
        {"stream_id": TAG, "is_complete": True},
        {
            "type": "response",
            "stream_id": TAG,
            "status": "file_complete",
            "file_name": NAME,
            "file_size": 10,
            "file_path": f"/tmp/upload/12345/{TAG}__{NAME}",
            "sha256": "a" * 64,
            "received_chunks": 1,
            "total_chunks": 1,
        },
    ),
    "download_file_stream": (IMAGE, STREAM_RECEIPT),
    "download_file_record_stream": (
        {"file": "https://grouptalk.c2c.qq.com/test.amr"},
        STREAM_RECEIPT,
    ),
    "download_file_image_stream": (IMAGE, STREAM_RECEIPT),
    "download_file": (
        {"url": IMAGE["file"], "name": NAME},
        {"file": "/sample/data/downloads/" + NAME},
    ),
    "list_filesets": ({}, [FLASH_ITEM]),
    "get_fileset_info": (FILESET, FILESET | {"file_list": [FLASH_ITEM]}),
    "get_flash_file_list": (FILESET, [FLASH_ITEM]),
    "get_flash_file_url": (FILESET | {"file_index": 1}, {"url": FLASH_URL}),
    "get_share_link": (FILESET, "https://qfile.qq.com/q/shared"),
    "rename_flash_file": (FILESET | {"new_name": "图片"}, None),
    "delete_flash_file": (FILESET, None),
    "send_flash_msg": (FILESET | GROUP, {"message_id": 0}),
    "download_fileset": (
        FILESET | {"file_index": 1},
        {"url": FLASH_URL, "file_size": 2, "file_name": "图.png"},
    ),
    "create_flash_task": (
        {"files": [IMAGE | {"name": "图.png"}], "name": "图集"},
        FILESET | {"task_id": "set"},
    ),
    "get_ai_characters": (
        GROUP,
        [{"type": "通用", "characters": [{"character_id": "v1", "character_name": "明亮"}]}],
    ),
    "get_ai_record": (AI, "https://multimedia.nt.qq.com/sample.silk"),
    "send_group_ai_record": (AI, SENT),
    "ocr_image": (
        {"image": IMAGE["file"]},
        {"language": "zh", "texts": [{"text": "读书时间", "confidence": 98}]},
    ),
    **{
        a: (
            {"file_id": "cached"},
            {"file": IMAGE["file"], "url": IMAGE["file"], "file_name": "asset", "file_size": "230"},
        )
        for a in ("get_file", "get_record", "get_image")
    },
    "get_qun_album_list": (GROUP, {"album_list": [], "attach_info": "", "has_more": False}),
    "get_group_album_media_list": (ALBUM, {"mediaList": [], "nextAttachInfo": ""}),
    "set_group_album_media_like": (PHOTO | {"batch_id": "12"}, {"status": 0}),
    "cancel_group_album_media_like": (PHOTO | {"batch_id": "12"}, {"status": 1}),
    "do_group_album_comment": (
        PHOTO | {"content": "好看"},
        {"id": "9", "content": [{"content": "好看"}], "user": {"uin": "12345"}},
    ),
    "del_group_album_media": (PHOTO, {"success": True}),
    "upload_image_to_qun_album": (ALBUM | IMAGE | {"album_name": "假期"}, None),
    "upload_video_to_qun_album": (
        ALBUM | {"file": "https://gchat.qpic.cn/example.mp4", "album_name": "假期"},
        {"id": "example-video"},
    ),
    **{
        a: (GROUP | MESSAGE, None)
        for a in ("set_group_todo", "cancel_group_todo", "complete_group_todo")
    },
    **{a: (MESSAGE, None) for a in ("set_essence_msg", "delete_essence_msg")},
    "get_group_todo_list": (GROUP, []),
    "get_essence_msg_list": (GROUP, []),
    "get_group_info_ex": (GROUP, GROUP_INFO),
    "get_group_detail_info": (GROUP, GROUP_INFO),
    "get_group_honor_info": (
        GROUP,
        {
            "group_id": 23456,
            "talkative_list": [],
            "performer_list": [],
            "legend_list": [],
            "emotion_list": [],
            "strong_newbie_list": [],
        },
    ),
    "get_group_admin_settings": (
        GROUP,
        {
            "add_type": 0,
            "robot_member_switch": 1,
            "robot_member_examine": 0,
            "member_invite_policy": "disabled",
            "allow_member_upload_album": True,
            "allow_member_temporary_session": False,
            "allow_member_create_group": False,
            "new_member_history_visible": True,
            "no_finger_open": 1,
            "no_code_finger_open": 0,
        },
    ),
    "get_group_admin_permissions": (
        MEMBER,
        {
            "group_id": 23456,
            "user_id": 12345,
            "recall_member_message": True,
            "kick_member": True,
            "kick_member_per_day": 20,
            "receive_verify": None,
        },
    ),
    "set_group_admin_permissions": (
        MEMBER | {"kick_member": True, "kick_member_per_day": 10},
        None,
    ),
    "set_group_admin_receive_verify": (MEMBER | {"enable": False}, None),
    "set_group_search": (GROUP | {"no_finger_open": 0}, None),
    "set_group_member_permissions": (GROUP | {"allow_member_upload_album": True}, None),
    "set_group_whole_ban": (GROUP | {"enable": True}, None),
    "set_group_leave": (GROUP | {"is_dismiss": False}, None),
    "set_group_special_title": (MEMBER | {"special_title": "阅读家"}, None),
    "set_group_kick": (MEMBER, None),
    "set_group_kick_members": (GROUP | {"user_id": ["12345", "45678"]}, None),
    "set_group_ban": (MEMBER | {"duration": 0}, None),
    "set_group_admin": (MEMBER | {"enable": True}, None),
    "set_group_add_option": (GROUP | {"add_type": 2}, None),
    "set_group_member_invite_policy": (GROUP | {"policy": "disabled"}, None),
    "set_group_new_member_history_visibility": (GROUP | {"visible": True}, None),
    "set_group_robot_add_option": (GROUP | {"robot_member_switch": 1}, None),
    "get_group_tags": ({"group_class": 1}, {"tags": [{"type": 2, "name": "测试"}]}),
    "add_group_tag": ({"group_class": 1, "name": "测试"}, None),
    "delete_group_tag": ({"group_class": 1, "name": "测试"}, None),
    "_send_group_notice": (GROUP | {"content": "测试", "popup": True}, None),
    "_del_group_notice": (GROUP | {"notice_id": "id"}, None),
    "_mark_all_as_read": ({}, None),
    "mark_group_msg_as_read": (GROUP | MESSAGE, None),
    "mark_private_msg_as_read": (USER | MESSAGE, None),
    "mark_msg_as_read": (MESSAGE | {"target_id": "12345"}, None),
    "set_friends_category": ({"uin": "12345", "categoryId": 0}, None),
    "get_unidirectional_friend_list": ({}, [{"uint64_uin": "12345"}]),
    "_get_friend_dress": (USER, {"target_uin": "12345", "items": [{"name": "花", "kind": "挂件"}]}),
    "delete_friend": (USER, None),
    "set_diy_online_status": ({"face_id": "0", "wording": "休息"}, None),
    "translate_en2zh": ({"words": ["cat"]}, {"words": ["猫"]}),
    "get_collection_list": ({}, {"errCode": 0, "collectionSearchList": {"collectionItemList": []}}),
    "get_online_clients": ({}, {"clients": [{"device_name": "手机", "device_kind": "手机"}]}),
    "get_group_system_msg": ({}, []),
    "get_group_ignored_notifies": ({}, []),
    "get_group_ignore_add_request": ({}, []),
    "get_doubt_friends_add_request": ({}, []),
    "set_doubt_friends_add_request": ({"flag": "example", "approve": False}, None),
    "set_friend_add_request": ({"flag": "example", "approve": False}, None),
    "set_group_add_request": ({"flag": "example", "sub_type": "add", "approve": False}, None),
    "fetch_sys_faces": ({}, {"packs": []}),
    "search_sys_faces": ({"query": "太阳"}, {"faces": []}),
    "fetch_face_entity": ({"face_id": 0}, {"q_sid": "0", "q_des": "惊讶", "is_super": False}),
    "fetch_super_face_id": ({"face_id": 0}, {"is_super": False}),
    "fetch_custom_face": ({"count": 3}, ["sample-id"]),
    "fetch_custom_face_detail": ({"count": 3}, [{"emoji_id": "a", "resId": "a", "desc": "花"}]),
    "modify_custom_face": ({"emoji_id": "a", "desc": "风景"}, None),
    "move_custom_face_to_front": ({"emoji_id": "a"}, None),
    "delete_custom_face": ({"emoji_id": "a"}, None),
    "add_custom_face": (IMAGE, {"emoji_id": "a"}),
    "send_custom_face": (USER | {"emoji_id": "a", "reply_to": "-15"}, SENT),
    "get_msg_emoji_likes": (
        MESSAGE,
        [{"emoji_id": "1", "emoji_type": 1, "count": 1, "users": [{"user_id": 12345}]}],
    ),
    "fetch_emoji_like": (
        MESSAGE | {"emojiId": "1", "count": 10},
        {"result": 0, "emojiLikesList": [], "cookie": "", "isLastPage": True},
    ),
    "set_qq_profile": ({"nickname": "小雨", "personal_note": "今天有雨", "sex": 0}, None),
    "set_self_longnick": ({"longNick": "散步中"}, {}),
    "set_qq_avatar": (IMAGE, None),
    "set_online_status": ({"status": 11, "ext_status": 0, "battery_status": 90}, None),
    "set_input_status": (USER | {"event_type": 0}, {}),
    "set_friend_remark": (USER | {"remark": "同学"}, None),
    "set_group_card": (MEMBER | {"card": "新名片"}, None),
    "set_group_name": (GROUP | {"group_name": "示例小组"}, None),
    "set_group_portrait": (GROUP | IMAGE, None),
    "set_group_remark": (GROUP | {"remark": "小组"}, None),
    "send_like": (USER | {"times": 10}, None),
    "get_profile_like": (USER | {"count": 10, "start": 0}, PROFILE_LIKES),
    "friend_poke": (USER, None),
    "group_poke": (MEMBER, None),
    "send_poke": (MEMBER, None),
    "set_msg_emoji_like": (REACTION | {"set": False}, None),
    "get_emoji_likes": (REACTION, {"emoji_like_list": [{"user_id": "12345", "nick_name": ""}]}),
    "send_group_sign": (GROUP, {}),
    "get_mini_app_ark": (APP, APP_RESULT),
    "send_ark_share": (USER, {"arkMsg": json.dumps({"app": "com.tencent.contact.lua"})}),
    "send_group_ark_share": (GROUP, json.dumps({"app": "com.tencent.qun.invite"})),
    "get_group_share_link": (GROUP, {"url": "https://qm.qq.com/example"}),
    "click_inline_keyboard_button": (
        BUTTON,
        {
            "status": 0,
            "result": 0,
            "errMsg": "",
            "promptText": "",
            "promptType": 0,
            "promptIcon": 0,
        },
    ),
    "send_msg": (GROUP | {"message": [REPLY, TEXT]}, SENT),
    "send_tuwen_ark": (
        USER | {"title": "标题", "desc": "示例", "jump_url": "https://example.com/read"},
        None,
    ),
    "upload_forward_msg": (
        GROUP | {"message": [NODE]},
        {"group_id": 23456, "res_id": "resource", "forward_id": "resource", "message_id": 0},
    ),
    "send_forward_msg": (USER | {"message": [NODE]}, SENT | {"forward_id": "a", "res_id": "a"}),
    "forward_friend_single_msg": (USER | MESSAGE, SENT),
    "forward_group_single_msg": (GROUP | MESSAGE, SENT),
    "delete_msg": (MESSAGE, None),
    "get_msg": (MESSAGE, EVENT),
    "get_friend_msg_history": (USER | HISTORY, {"messages": [EVENT]}),
    "get_group_msg_history": (GROUP | HISTORY, {"messages": [GROUP_EVENT]}),
    "get_forward_msg": ({"id": "example"}, {"messages": [FORWARD_EVENT]}),
    "fetch_ptt_text": (MESSAGE, {"text": "早上好"}),
    "get_friend_list": ({}, [FRIEND]),
    "get_friends_with_category": (
        {},
        [{"categoryId": 0, "categoryName": "同学", "categoryMbCount": 1, "buddyList": [FRIEND]}],
    ),
    "get_stranger_info": (USER, FRIEND | {"sex": "unknown", "age": 0, "long_nick": "散步中"}),
    "nc_get_user_status": (USER, {"status": 10, "ext_status": 0}),
    "get_group_list": ({"no_cache": True}, [GROUP_INFO]),
    "get_group_info": (GROUP, GROUP_INFO),
    "get_group_member_info": (MEMBER, MEMBER_INFO),
    "get_group_member_list": (GROUP, [MEMBER_INFO]),
    "get_group_at_all_remain": (GROUP, QUOTA),
    "get_group_signed_list": (GROUP, [{"user_id": 12345, "nick": "阿友", "time": 1, "rank": 1}]),
    "_get_group_notice": (GROUP, [NOTICE]),
    "get_group_shut_list": (GROUP, [{"user_id": 12345, "nickname": "阿友", "shut_up_time": 1}]),
    "get_group_file_system_info": (
        GROUP,
        {"file_count": 0, "limit_count": 12, "used_space": 0, "total_space": 1234},
    ),
    "get_group_root_files": (GROUP, {"files": [], "folders": []}),
    "get_group_files_by_folder": (GROUP | {"folder_id": "d"}, {"files": [], "folders": []}),
    "get_group_file_url": (
        GROUP | {"file_id": "/test", "busid": 102},
        {"url": "https://gzc-dfsdown.mail.ftn.qq.com/ftn_handler/1234/?fname=/test"},
    ),
    "create_group_file_folder": (
        GROUP | {"name": "共享", "parent_id": "/"},
        {
            "result": {"retCode": 0},
            "groupItem": {"folderInfo": {"folderId": "a", "folderName": "共享"}},
        },
    ),
    "delete_group_folder": (GROUP | {"folder_id": "a"}, None),
    "rename_group_file_folder": (GROUP | {"folder_id": "a", "new_folder_name": "归档"}, None),
    "delete_group_file": (GROUP | {"file_id": "f"}, None),
    "trans_group_file": (GROUP | {"file_id": "f"}, {"ok": True}),
    "move_group_file": (
        GROUP | {"file_id": "f", "parent_directory": "/", "target_directory": "d"},
        None,
    ),
    "rename_group_file": (
        GROUP | {"file_id": "f", "current_parent_directory": "/", "new_name": "示例.txt"},
        {"ok": True},
    ),
    "upload_group_file": (GROUP | IMAGE | {"folder_id": "/", "name": "群聊.png"}, {"file_id": "f"}),
    "upload_private_file": (USER | IMAGE | {"name": "私聊.png"}, {"file_id": "f"}),
}


def test_exact_version_and_reviewed_subset():
    assert sl.recognize(VERSION_DATA) == sl.VERSION
    for bad in (
        None,
        {},
        {"app_name": "NapCat.Onebot"},
        {"app_version": "2.4.2"},
        {"app_version": "2.4.3-node"},
        {"protocol_version": "v12"},
    ):
        assert sl.recognize(VERSION_DATA | bad if bad else bad) is None
    assert set(EXAMPLES) | SL_TYPES.keys() == sl.ACTIONS
    assert EXAMPLES.keys() >= sl.GROUP_ONLY
    assert sl.ACTIONS.isdisjoint(ALIASES)
    for action in SL_TYPES:
        assert sl.field_types(action) == SL_TYPES[action]
    for action in (
        "set_group_anonymous",
        "get_cookies",
        "send_packet",
        "get_recent_contact",
        "unknown",
    ):
        assert action not in sl.ACTIONS
        with pytest.raises(ScopeError):
            sl.field_types(action)
        with pytest.raises(ScopeError):
            sl.prepare(action, {})
        assert not sl.validate_result(action, {}, None)


@pytest.mark.parametrize("action", EXAMPLES)
def test_each_resolved_contract_and_ok_receipt(action):
    if action in sl.EXCLUSIVE:
        assert action not in lock()["actions"] and sl.EXCLUSIVE[action][0] not in NON_BUSINESS
    else:
        info = lock()["actions"][action]
        assert info["kind"] not in NON_BUSINESS and not info.get("upstream_stub")
    p, receipt = EXAMPLES[action]
    before = deepcopy(p)
    prepared = sl.prepare(action, p)
    assert p == before
    for k in p.keys() & {"group_id", "user_id", "message_id", "msg_seq", "bot_appid"}:
        if isinstance(p[k], list):
            assert prepared[k] == [int(v) for v in p[k]]
        else:
            assert type(prepared[k]) is int and prepared[k] == int(p[k])
    assert sl.validate_result(action, p, receipt)
    assert not sl.validate_result(action, p, {"result": -1})
    with pytest.raises(ScopeError):
        sl.prepare(action, p | {"raw": "unreviewed"})


def test_project_only_bound_references_and_real_parameter_names():
    def schema(action):
        return plan_schema(action, sl.field_types(action), wire(action))

    assert set(schema("get_group_msg_history")["properties"]) == {
        "group_ref",
        "message_ref",
        "count",
        "reverse_order",
    }
    assert set(schema("set_group_portrait")["properties"]) == {
        "group_ref",
        "resource_ref",
        "ordinal",
    }
    assert set(schema("get_mini_app_ark")["properties"]) == {"card_ref"}
    assert set(schema("set_group_card")["properties"]) == {"group_ref", "person_ref", "card"}
    assert valid(schema("set_qq_profile"), {"personal_note": "午休中"})
    assert valid(schema("set_qq_profile"), {"sex": 0})
    assert not valid(schema("set_qq_profile"), {"sex": 3})
    assert not valid(schema("set_group_card"), {})
    assert not valid(schema("send_like"), {"user_id": 12345})
    assert not valid(schema("set_qq_avatar"), IMAGE)
    assert not valid(schema("get_mini_app_ark"), APP)
    assert not valid(schema("send_msg"), {"message": [TEXT]})
    assert not valid(schema("click_inline_keyboard_button"), BUTTON)


def test_wire_differences_preserve_meaning():
    assert sl.prepare("set_qq_profile", {"sex": 0}) == {"sex": 0}
    assert sl.prepare("get_profile_like", {}) == {}
    assert sl.prepare("send_poke", USER) == {"user_id": 12345}
    assert sl.prepare("get_group_msg_history", GROUP | HISTORY) == {
        "group_id": 23456,
        "message_id": -456,
        "count": 20,
    }
    assert sl.prepare("send_forward_msg", USER | {"message": [NODE]}) == {
        "user_id": 12345,
        "message": [{"type": "node", "data": {"id": "-456"}}],
    }
    assert sl.prepare("set_msg_emoji_like", REACTION | {"set": False})["set"] is False
    assert sl.prepare("get_mini_app_ark", APP | {"type": "weibo"})["type"] == "weibo"
    assert sl.prepare("send_msg", USER | {"message": [TEXT]})["message"] == [TEXT]
    attachment = {"type": "image", "data": {"file": "base64://QQ=="}}
    assert sl.prepare("send_msg", USER | {"message": [attachment]})["message"] == [attachment]


@pytest.mark.parametrize(
    "action,params",
    [
        ("set_qq_profile", {}),
        ("set_qq_profile", {"sex": 3}),
        ("set_qq_profile", {"sex": True}),
        ("set_qq_avatar", {"file": "file:///unbound.png"}),
        ("set_group_portrait", GROUP | {"file": "https://example.com/any.png"}),
        ("set_group_name", GROUP),
        ("set_group_card", MEMBER),
        ("set_self_longnick", {}),
        ("set_online_status", {"status": 0}),
        ("send_like", USER | {"times": 0}),
        ("send_like", USER | {"times": 11}),
        ("send_like", {"user_id": "9007199254740993"}),
        ("send_like", {"user_id": "-12345"}),
        ("send_msg", {"message": [TEXT]}),
        ("send_msg", MEMBER | {"message": [TEXT]}),
        ("send_msg", USER | {"message": [NODE]}),
        ("send_msg", USER | {"message": [{"type": "file", "data": {"file": "file:///x"}}]}),
        ("send_forward_msg", USER | {"message": [{"type": "node", "data": {"id": "0"}}]}),
        ("get_msg", {"message_id": "2147483648"}),
        ("get_friend_msg_history", USER | {"message_seq": "55"}),
        ("get_group_msg_history", GROUP | {"message_id": "0"}),
        ("get_mini_app_ark", APP | {"type": "other"}),
        ("get_friend_list", {"no_cache": True}),
        ("send_ark_share", MEMBER),
    ],
)
def test_reject_unbound_ignored_or_ambiguous_parameters(action, params):
    with pytest.raises(ScopeError):
        sl.prepare(action, params)


@pytest.mark.parametrize(
    "action,data",
    [
        ("set_qq_profile", {}),
        ("set_self_longnick", None),
        ("send_group_sign", None),
        ("set_group_card", {"ok": True}),
        ("get_profile_like", {"voteInfo": {}}),
        ("get_profile_like", PROFILE_LIKES | {"voteInfo": {"total_count": False, "new_count": 1}}),
        ("get_stranger_info", FRIEND | {"nickname": ""}),
        ("get_group_info", GROUP_INFO | {"group_name": ""}),
        ("get_group_member_info", MEMBER_INFO | {"user_id": 88888}),
        ("get_group_member_list", [MEMBER_INFO, MEMBER_INFO | {"group_id": 88888}]),
        ("get_group_signed_list", []),
        ("send_ark_share", {"arkMsg": "not JSON"}),
        ("send_group_ark_share", '{"app":"com.tencent.contact.lua"}'),
        ("get_mini_app_ark", {"data": {}}),
        ("click_inline_keyboard_button", {"status": 0, "result": 1}),
        ("click_inline_keyboard_button", {"status": 0, "result": False}),
        ("send_msg", {"message_id": 0}),
        ("send_msg", {"message_id": True}),
        ("send_msg", {"message_id": "-456"}),
        ("send_msg", {"message_id": 2**31}),
        ("get_msg", EVENT | {"message_id": -999, "real_id": -999}),
        ("get_msg", EVENT | {"real_id": -999}),
        ("get_group_msg_history", {"messages": [GROUP_EVENT | {"group_id": 88888}]}),
        ("get_friend_msg_history", {"messages": [GROUP_EVENT]}),
        ("send_forward_msg", SENT),
    ],
)
def test_bad_acknowledgements_do_not_become_handles_or_final_state(action, data):
    assert not sl.validate_result(action, EXAMPLES[action][0], data)


def test_voice_synthesis_is_a_potential_group_publication_on_both_vendors():
    from ling.capabilities.qq_catalog import row_for

    for name in ("qq_get_ai_record", "qq_send_group_ai_record"):
        row = row_for(name)
        assert row["requires_confirmation"] and row["effect"] == "external_write"
        assert row["retry"] == "never_repeat_without_evidence"
        assert "4.18.42" in row["versions"] and sl.VERSION in row["versions"]
    assert row_for("qq_get_ai_characters")["effect"] == "read_only"
