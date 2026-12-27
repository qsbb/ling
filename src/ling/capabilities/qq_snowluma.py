"""SnowLuma 2.4.2 OneBot v11 business contracts, independent of NapCat's lock.

Source: TomyJan/SnowLuma f2ea3354f8bbe8672cbb4ae6a2b4e1fbeff44faf,
packages/onebot/src/{actions,action-result-schemas.ts,instance-context.ts}.
Only reviewed actions are available. The input is produced by qq_objects after
reference resolution. Receipt validation does not establish a final effect.
"""

from __future__ import annotations

import json
from copy import deepcopy
from typing import Any, TypeGuard

from ling.capabilities import qq_contacts, qq_expressions, qq_flash, qq_sharing
from ling.capabilities import qq_snowluma_albums as albums
from ling.capabilities import qq_snowluma_files as files
from ling.capabilities import qq_snowluma_groups as groups
from ling.capabilities import qq_snowluma_media as media
from ling.capabilities import qq_snowluma_streams as streams
from ling.capabilities.qq_observation import MID, NUM, cdn_url
from ling.capabilities.qq_params import native_schema, valid
from ling.capabilities.qq_qzone import SL_TYPES
from ling.capabilities.qq_state import ScopeError

VERSION = "snowluma-2.4.2"
GROUP_ONLY = frozenset(
    {
        "set_msg_emoji_like",
        "get_emoji_likes",
        "click_inline_keyboard_button",
        "get_group_msg_history",
        *qq_expressions.REACTIONS,
        *groups.GROUP_ONLY,
    }
)


def recognize(data: Any) -> str | None:
    if (
        isinstance(data, dict)
        and data.get("app_name") == "SnowLuma"
        and data.get("app_version") == "2.4.2-node"
        and data.get("protocol_version") == "v11"
    ):
        return VERSION
    return None


_USER = {"user_id": "string"}
_GROUP = {"group_id": "string"}
_MEMBER = _USER | _GROUP
_MESSAGE = {"message_id": "string"}
_DEST = {"user_id?": "string", "group_id?": "string"}
_CACHE = {"no_cache?": "boolean"}
# qq_objects adds disable_get_url for NapCat. SL has no such flag and uses a
# signed message ID (never a sequence number) as its pagination anchor.
_HISTORY = {
    "message_id?": "string",
    "count?": "integer",
    "reverse_order?": "boolean",
    "disable_get_url?": "=true",
}
_EMOJI = _MESSAGE | {"emoji_id": "string"}


def _segment(kind: str, fields: dict[str, Any]) -> dict[str, Any]:
    return {"fields": {"type": "=" + json.dumps(kind), "data": {"fields": fields}}}


_SEGMENTS = {
    "one": [
        _segment("text", {"text": "string"}),
        _segment("reply", {"id": "string"}),
        _segment("face", {"id": "string"}),
        _segment("json", {"data": "string"}),
        *(_segment(k, {"file": "string"}) for k in ("record", "image", "video", "file")),
    ]
}
_NODE = _segment("node", {"id": "string", "nickname?": '=""', "content?": "=[]"})

# Ling's resolved fields and the expected data inside an OK OneBot envelope.
# Omitted identifiers cannot silently select an unintended destination. In
# particular, SL defaults a missing group card/name to an empty string.
_CONTRACTS: dict[str, tuple[dict[str, Any], str]] = {
    **groups.CONTRACTS,
    **files.CONTRACTS,
    **qq_flash.CONTRACTS,
    **media.CONTRACTS,
    **streams.CONTRACTS,
    **albums.CONTRACTS,
    **qq_contacts.CONTRACTS,
    "fetch_sys_faces": ({}, "expression"),
    "search_sys_faces": ({"query": "string"}, "expression"),
    "fetch_face_entity": ({"face_id": "integer"}, "expression"),
    "fetch_super_face_id": ({"face_id": "integer"}, "expression"),
    "fetch_custom_face": ({"count": "integer"}, "expression"),
    "fetch_custom_face_detail": ({"count": "integer"}, "expression"),
    "modify_custom_face": ({"emoji_id": "string", "desc": "string"}, "null"),
    "move_custom_face_to_front": ({"emoji_id": "string"}, "null"),
    "delete_custom_face": ({"emoji_id": "string"}, "null"),
    "add_custom_face": ({"file": "string"}, "expression"),
    "send_custom_face": (_DEST | {"emoji_id": "string", "reply_to?": "string"}, "sent"),
    "get_msg_emoji_likes": (_MESSAGE, "expression"),
    "fetch_emoji_like": (
        _MESSAGE | {"emojiId": "string", "count": "integer", "cookie?": "string"},
        "expression",
    ),
    "set_qq_profile": (
        {"nickname?": "string", "personal_note?": "string", "sex?": "integer"},
        "null",
    ),
    "set_self_longnick": ({"longNick": "string"}, "empty"),
    "set_qq_avatar": ({"file": "string"}, "null"),
    "set_online_status": (
        {"status": "integer", "ext_status?": "integer", "battery_status?": "integer"},
        "null",
    ),
    "set_input_status": (_USER | {"event_type": "integer"}, "empty"),
    "set_friend_remark": (_USER | {"remark": "string"}, "null"),
    "set_group_card": (_MEMBER | {"card": "string"}, "null"),
    "set_group_name": (_GROUP | {"group_name": "string"}, "null"),
    "set_group_portrait": (_GROUP | {"file": "string"}, "null"),
    "set_group_remark": (_GROUP | {"remark": "string"}, "null"),
    "send_like": (_USER | {"times?": "integer"}, "null"),
    "get_profile_like": ({"user_id?": "string", "start?": "integer", "count?": "integer"}, "likes"),
    "friend_poke": (_USER, "null"),
    "group_poke": (_MEMBER, "null"),
    "send_poke": (_USER | {"group_id?": "string"}, "null"),
    "set_msg_emoji_like": (_EMOJI | {"set?": "boolean"}, "null"),
    "get_emoji_likes": (_EMOJI, "reactions"),
    "send_group_sign": (_GROUP, "empty"),
    "get_mini_app_ark": (
        {
            "type": {"enum": ["bili", "weibo"]},
            "jumpUrl": "string",
            "picUrl?": "string",
            "desc?": "string",
            "title?": "string",
        },
        "miniapp",
    ),
    "send_ark_share": (_USER, "contact_card"),
    "send_group_ark_share": (_GROUP, "group_card"),
    "get_group_share_link": (_GROUP | {"need_short_url?": "boolean"}, "link"),
    "click_inline_keyboard_button": (
        _GROUP
        | {
            "bot_appid": "string",
            "msg_seq": "string",
            "button_id": "string",
            "callback_data": "string",
        },
        "button",
    ),
    "send_msg": (_DEST | {"message": [_SEGMENTS]}, "sent"),
    qq_sharing.UPLOAD: ({"group_id?": "string", "message": [_NODE]}, "uploaded_forward"),
    qq_sharing.CARD: (
        _DEST
        | {
            "title": "string",
            "desc": "string",
            "summary?": "string",
            "preview_url?": "string",
            "jump_url": "string",
        },
        "null",
    ),
    "send_forward_msg": (_DEST | {"message": [_NODE]}, "forwarded"),
    "forward_friend_single_msg": (_USER | _MESSAGE, "sent"),
    "forward_group_single_msg": (_GROUP | _MESSAGE, "sent"),
    "delete_msg": (_MESSAGE, "null"),
    "get_msg": (_MESSAGE, "message"),
    "get_friend_msg_history": (_USER | _HISTORY, "private_history"),
    "get_group_msg_history": (_GROUP | _HISTORY, "group_history"),
    "get_forward_msg": ({"id": "string"}, "nodes"),
    "fetch_ptt_text": (_MESSAGE, "transcript"),
    "get_friend_list": ({}, "friends"),
    "get_friends_with_category": ({}, "categories"),
    "get_stranger_info": (_USER, "profile"),
    "nc_get_user_status": (_USER, "status"),
    "get_group_list": (_CACHE, "groups"),
    "get_group_info": (_GROUP | _CACHE, "group"),
    "get_group_member_info": (_MEMBER | _CACHE, "member"),
    "get_group_member_list": (_GROUP | _CACHE, "members"),
    "get_group_at_all_remain": (_GROUP, "mention_quota"),
    "get_group_signed_list": (_GROUP, "signed"),
    "_get_group_notice": (_GROUP, "notices"),
    "get_group_shut_list": (_GROUP, "muted"),
    "get_group_file_system_info": (_GROUP, "storage"),
}
# Actions absent from the NapCat lock need their own product and evidence labels.
EXCLUSIVE = {
    **groups.EXCLUSIVE,
    **files.EXCLUSIVE,
    **qq_flash.EXCLUSIVE,
    qq_sharing.UPLOAD: (
        "P",
        "消息.仅上传合并转发资源",
        "原会话的原始节点，返回资源引用，不发送消息",
    ),
    qq_sharing.CARD: (
        "P",
        "消息.发送图文分享卡片",
        "核实原链接、封面和目标，平台没有可撤回的消息号",
    ),
    **qq_contacts.EXCLUSIVE,
    "fetch_sys_faces": ("R", "表情.按分组浏览系统表情", "使用 emoji_ref 发原生表情"),
    "search_sys_faces": (
        "R",
        "表情.按名称、别名或编号搜索系统表情",
        "可选结果用于原生表情发送或回应",
    ),
    "fetch_face_entity": ("R", "表情.按编号查询系统表情", "核对编号及超级表情标记"),
    "fetch_super_face_id": ("R", "表情.判断是否为超级表情", "不据此推断播放效果"),
    "modify_custom_face": (
        "W",
        "表情.修改收藏表情备注",
        "按原表情核对新备注。空字符串清空备注，只能核实已提交",
    ),
    "move_custom_face_to_front": ("W", "表情.将收藏表情移到首位", "仅限本人现有收藏"),
    "send_custom_face": ("P", "表情.发送收藏表情，可回复原消息", "单独核验发送回执"),
    "get_msg_emoji_likes": ("R", "表态.查看原群消息的所有表情回应", "返回每种表情与数量"),
    "get_qzone_home_feeds": ("R", "QQ 空间.浏览本人或好友的空间主页", "只读原主页及其分页"),
    "get_qzone_feed_detail": ("R", "QQ 空间.读取用于分享的完整动态", "按原说说编号核实动态"),
    "get_qzone_share_ark": (
        "P",
        "QQ 空间.创建动态分享卡片，可能产生公开链接并显示作者账号",
        "确认生成后重读原动态取得卡片引用。另行确认发送",
    ),
}
ACTIONS = frozenset(_CONTRACTS) | frozenset(SL_TYPES)


def field_types(action: str) -> dict[str, Any]:
    if action in SL_TYPES:
        return SL_TYPES[action]
    if action not in _CONTRACTS:
        raise ScopeError("unsupported_snowluma_action")
    return {"fields": deepcopy(_CONTRACTS[action][0]), "snowluma": True}


def _message_id(value: Any) -> bool:
    return type(value) is int and -(2**31) <= value < 2**31 and value != 0


def _number(value: str, *, message: bool = False) -> int:
    # SnowLuma parses JSON numbers as JS Number. A rounded ID changes the target.
    if not (MID if message else NUM).fullmatch(value):
        raise ScopeError("invalid_snowluma_identifier")
    number = int(value)
    if not (_message_id(number) if message else number < 2**53):
        raise ScopeError("invalid_snowluma_identifier")
    return number


def prepare(action: str, p: dict[str, Any]) -> dict[str, Any]:
    """Encode resolved references. Keep the original string IDs for Ling readback."""
    if action not in _CONTRACTS or not valid(native_schema(field_types(action)), p):
        raise ScopeError("snowluma_signature_mismatch")
    wire = dict(p)
    for key in ("group_id", "user_id", "message_id", "msg_seq", "bot_appid", "target_id"):
        if key in p:
            if action == "set_group_kick_members" and key == "user_id":
                wire[key] = [_number(user) for user in p[key]]
                if not wire[key] or len(set(wire[key])) != len(wire[key]):
                    raise ScopeError("invalid_group_targets")
            else:
                wire[key] = _number(p[key], message=key == "message_id")
    if action == "set_friends_category":
        wire["uin"] = _number(p["uin"])
    if action == "set_diy_online_status":
        code = p["face_id"]
        if not code.isascii() or not code.isdigit() or len(code) > 6:
            raise ScopeError("invalid_status_face")
        wire["face_id"] = int(code)
    if action in qq_flash.CONTRACTS:
        qq_flash.prepare(action, p)
    if action in streams.CONTRACTS:
        streams.prepare(action, p)
    if action in media.CONTRACTS:
        media.prepare(action, p)
    if action in groups.CONTRACTS:
        groups.prepare(action, p, wire)
    if action == "send_custom_face":
        if ("group_id" in p) == ("user_id" in p):
            raise ScopeError("missing_or_ambiguous_send_target")
        if "reply_to" in p:
            wire["reply_to"] = _number(p["reply_to"], message=True)
    if action == "fetch_custom_face":
        wire["return_type"] = "id"
    if action in {"get_friend_msg_history", "get_group_msg_history"}:
        wire.pop("disable_get_url", None)
    if action == qq_sharing.CARD:
        if ("group_id" in p) == ("user_id" in p) or not p["title"].strip() or not p["desc"].strip():
            raise ScopeError("invalid_link_card")
        if qq_sharing.public_link(p["jump_url"])[0] != p["jump_url"] or (
            "preview_url" in p and not cdn_url(p["preview_url"])
        ):
            raise ScopeError("invalid_link_card_source")
    if action in {"send_msg", "send_forward_msg", qq_sharing.UPLOAD}:
        if (action != qq_sharing.UPLOAD and ("group_id" in p) == ("user_id" in p)) or not p[
            "message"
        ]:
            raise ScopeError("missing_or_ambiguous_send_target")
        for segment in p["message"]:
            data = segment["data"]
            if segment["type"] in {"node", "reply"}:
                _number(data["id"], message=True)
            if "file" in data and not data["file"].startswith("base64://"):
                raise ScopeError("unsupported_attachment_origin")
        if action in {"send_forward_msg", qq_sharing.UPLOAD}:
            # SL resolves an original by ID. Empty anonymous custom nodes are not originals.
            wire["message"] = [
                {"type": "node", "data": {"id": node["data"]["id"]}} for node in p["message"]
            ]
    if action in files.UPLOADS | albums.UPLOADS | {
        "set_qq_avatar",
        "set_group_portrait",
        "add_custom_face",
    } and not cdn_url(p["file"]):
        raise ScopeError("unsupported_resource_origin")
    if action == "set_qq_profile" and (not p or p.get("sex", 0) not in (0, 1, 2)):
        raise ScopeError("invalid_snowluma_profile")
    if action == "set_online_status" and not p["status"]:
        raise ScopeError("invalid_snowluma_status")
    if action == "send_like" and not 1 <= p.get("times", 1) <= 10:
        raise ScopeError("invalid_like_count")
    return wire


def _rows(value: Any) -> TypeGuard[list[dict[str, Any]]]:
    return isinstance(value, list) and all(isinstance(row, dict) for row in value)


def _numbers(value: Any, *fields: str) -> bool:
    return isinstance(value, dict) and all(
        type(value.get(k)) is int and value[k] >= 0 for k in fields
    )


def _identity(value: Any, key: str, expected: str | None = None) -> bool:
    return (
        isinstance(value, dict)
        and type(value.get(key)) is int
        and 0 < value[key] < 2**53
        and (expected is None or str(value[key]) == expected)
    )


def _ark(value: Any, app: str) -> bool:
    if not isinstance(value, str):
        return False
    try:
        card = json.loads(value)
    except (ValueError, RecursionError):
        return False
    return isinstance(card, dict) and card.get("app") == app


def validate_result(action: str, p: dict[str, Any], data: Any) -> bool:
    """Validate success data before issuing references or interpreting a write."""
    if action not in _CONTRACTS:
        return False
    shape = _CONTRACTS[action][1]
    if action in qq_flash.CONTRACTS:
        return qq_flash.valid_result(action, p, data)
    if action in streams.CONTRACTS:
        return streams.valid_result(action, p, data)
    if action in media.READS or action == media.GENERATE:
        return media.valid_result(action, data)
    if action in albums.CONTRACTS:
        return albums.valid_result(action, p, data)
    if action in files.CONTRACTS:
        return files.valid_result(shape, p, data)
    if action in qq_contacts.CONTRACTS and action in qq_contacts.READS:
        return qq_contacts.valid_result(shape, p, data)
    if action in groups.READS:
        return groups.valid_result(shape, p, data)
    if shape == "expression":
        return qq_expressions.valid_result(action, p, data)
    if action == qq_sharing.UPLOAD:
        return qq_sharing.valid_upload(p, data)
    if shape == "null":
        return data is None
    if shape == "empty":
        return data == {}
    if shape == "group_card":
        return _ark(data, "com.tencent.qun.invite")
    if isinstance(data, list):
        if not _rows(data):
            return False
        if shape == "groups":
            return all(
                _identity(x, "group_id") and isinstance(x.get("group_name"), str) for x in data
            )
        if shape == "members":
            return all(validate_result("get_group_member_info", p, x) for x in data)
        if shape == "categories":
            return all(validate_result("get_friend_list", {}, x.get("buddyList")) for x in data)
        if shape == "friends":
            return all(_identity(x, "user_id") and isinstance(x.get("nickname"), str) for x in data)
        if shape == "muted":
            return all(_identity(x, "user_id") and _numbers(x, "shut_up_time") for x in data)
        if shape == "signed":
            # SL also returns [] on a failed web request, so absence is not established.
            return bool(data) and all(
                _identity(x, "user_id") and _numbers(x, "time", "rank") for x in data
            )
        if shape == "notices":
            return all(x.get("notice_id") and isinstance(x.get("message"), dict) for x in data)
        return False
    if not isinstance(data, dict):
        return False
    if any(str(data[k]) != str(p[k]) for k in ("user_id", "group_id") if k in p and k in data):
        return False
    if shape in {"sent", "forwarded", "message"}:
        if not _message_id(data.get("message_id")):
            return False
        if shape == "message":
            return (
                str(data["message_id"]) == str(p.get("message_id"))
                and data.get("real_id") == data["message_id"]
            )
        if shape == "forwarded":
            return isinstance(data.get("forward_id"), str) and bool(data["forward_id"])
        return True
    if shape in {"private_history", "group_history", "nodes"}:
        rows = data.get("messages")
        if not _rows(rows):
            return False
        if shape == "nodes":
            return all(
                type(x.get("message_id")) is int and isinstance(x.get("message"), list)
                for x in rows
            )
        return all(
            _message_id(x.get("message_id"))
            and (
                _identity(x, "group_id", p.get("group_id"))
                if shape == "group_history"
                else not x.get("group_id") and _identity(x, "user_id")
            )
            for x in rows
        )
    if shape == "likes":
        return (
            isinstance(data.get("uid"), str)
            and _numbers(data, "time")
            and _numbers(data.get("favoriteInfo"), "total_count", "today_count")
            and _numbers(data.get("voteInfo"), "total_count", "new_count")
        )
    if shape == "reactions":
        rows = data.get("emoji_like_list")
        return _rows(rows) and all(
            isinstance(x.get("user_id"), str) and NUM.fullmatch(x["user_id"]) for x in rows
        )
    if shape == "button":
        return _numbers(data, "result", "status") and data["result"] == data["status"] == 0
    if shape == "miniapp":
        card = data.get("data")
        return (
            isinstance(card, dict)
            and card.get("app") == "com.tencent.miniapp_01"
            and card.get("miniappShareOrigin") == 3
            and card.get("miniappOpenRefer") == "10002"
        )
    if shape == "contact_card":
        return _ark(data.get("arkMsg"), "com.tencent.contact.lua")
    if shape == "link":
        return isinstance(data.get("url"), str) and bool(data["url"])
    if shape == "transcript":
        return isinstance(data.get("text"), str) and bool(data["text"])
    if shape == "status":
        return _numbers(data, "status", "ext_status")
    if shape == "mention_quota":
        return type(data.get("can_at_all")) is bool and _numbers(
            data, "remain_at_all_count_for_group", "remain_at_all_count_for_uin"
        )
    if shape == "storage":
        return _numbers(data, "file_count", "limit_count", "used_space", "total_space")
    # get_*_info synthesizes empty group names / nicknames on a missing object.
    if shape == "group":
        return (
            _identity(data, "group_id", p.get("group_id"))
            and isinstance(data.get("group_name"), str)
            and bool(data["group_name"])
        )
    if shape in {"member", "profile"}:
        return (
            _identity(data, "user_id", p.get("user_id"))
            and isinstance(data.get("nickname"), str)
            and bool(data["nickname"])
            and (
                shape == "profile"
                or (
                    _identity(data, "group_id", p.get("group_id"))
                    and data.get("role") in ("owner", "admin", "member")
                )
            )
        )
    return False
