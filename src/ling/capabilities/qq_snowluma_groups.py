"""Group operations whose shape or readback differs from NapCat."""

from __future__ import annotations

from typing import Any

from ling.capabilities.qq_observation import cdn_url, clean
from ling.capabilities.qq_params import REF, TEXT, obj
from ling.capabilities.qq_state import BoundScope, ScopeError

GROUP = {"group_id": "string"}
MEMBER = GROUP | {"user_id": "string"}
MESSAGE = {"message_id": "string"}
TODO = {"set_group_todo", "cancel_group_todo", "complete_group_todo"}
MESSAGE_LIST = {"get_group_todo_list", "get_essence_msg_list"}
GROUP_ONLY = (
    TODO | MESSAGE_LIST | {"set_essence_msg", "delete_essence_msg", "mark_group_msg_as_read"}
)
ADMIN_ACCESS = {"set_group_admin_permissions", "set_group_admin_receive_verify"}
MARK = {
    "mark_group_msg_as_read": "group_id",
    "mark_private_msg_as_read": "user_id",
    "mark_msg_as_read": "target_id",
}
INVITES = ["disabled", "require_approval", "no_approval", "no_approval_under_100"]
DAILY_LIMITS = [0, 5, 10, 20, 50, 100, 200]
FLAGS = ("recall_member_message", "kick_member", "receive_verify")
SETTINGS: dict[str, dict[str, Any]] = {
    "set_group_member_permissions": {
        "allow_member_upload_album?": "boolean",
        "allow_member_temporary_session?": "boolean",
        "allow_member_create_group?": "boolean",
    },
    "set_group_add_option": {
        "add_type": "integer",
        "group_question?": "string",
        "group_answer?": "string",
    },
    "set_group_member_invite_policy": {"policy": {"enum": INVITES}},
    "set_group_new_member_history_visibility": {"visible": "boolean"},
    "set_group_search": {"no_finger_open?": "integer", "no_code_finger_open?": "integer"},
    "set_group_robot_add_option": {
        "robot_member_switch?": "integer",
        "robot_member_examine?": "integer",
    },
}
HONORS = ("talkative_list", "performer_list", "legend_list", "emotion_list", "strong_newbie_list")
EXCLUSIVE = {
    "get_group_admin_permissions": (
        "R",
        "群管理.查看指定管理员的权限和每日额度",
        "未返回的权限保持未知",
    ),
    "get_group_admin_settings": ("R", "群管理.查看入群、邀请、搜索及成员权限", "不展示验证答案"),
    "set_group_admin_permissions": (
        "A",
        "群管理.设置管理员的撤回及移除权限",
        "开启移除须指定每日人数，0 表示不限",
    ),
    "set_group_admin_receive_verify": (
        "A",
        "群管理.设置管理员是否接收入群验证",
        "与授予管理员身份分开",
    ),
    "get_group_todo_list": ("R", "群待办.查看本群待办", "只展示可核对原消息的内容"),
    "get_group_tags": ("R", "群分类.查看分类下的资料标签", "使用实际群分类编号，非群号"),
    "add_group_tag": ("A", "群分类.添加资料标签", "按分类编号修改，平台核对管理权限"),
    "delete_group_tag": ("D", "群分类.删除资料标签", "按分类编号和原标签名核对"),
}
CONTRACTS: dict[str, tuple[dict[str, Any], str]] = {
    **{a: (GROUP | fields, "null") for a, fields in SETTINGS.items()},
    **{a: (GROUP | MESSAGE, "null") for a in TODO},
    **{a: (GROUP, "group_messages") for a in MESSAGE_LIST},
    **{a: (MESSAGE | {k: "string"}, "null") for a, k in MARK.items()},
    "_mark_all_as_read": ({}, "null"),
    "set_group_leave": (GROUP | {"is_dismiss": "=false"}, "null"),
    "set_group_whole_ban": (GROUP | {"enable": "boolean"}, "null"),
    "set_group_admin": (MEMBER | {"enable": "boolean"}, "null"),
    "set_group_ban": (MEMBER | {"duration": "integer"}, "null"),
    "set_group_kick": (MEMBER | {"reject_add_request?": "boolean"}, "null"),
    "set_group_kick_members": (
        GROUP | {"user_id": ["string"], "reject_add_request?": "boolean"},
        "null",
    ),
    "set_group_special_title": (MEMBER | {"special_title": "string"}, "null"),
    "get_group_admin_permissions": (MEMBER, "admin_permissions"),
    "get_group_admin_settings": (GROUP, "settings"),
    "set_group_admin_permissions": (
        MEMBER
        | {
            "recall_member_message?": "boolean",
            "kick_member?": "boolean",
            "kick_member_per_day?": "integer",
        },
        "null",
    ),
    "set_group_admin_receive_verify": (MEMBER | {"enable": "boolean"}, "null"),
    "get_group_tags": ({"group_class": "integer"}, "tags"),
    "add_group_tag": ({"group_class": "integer", "name": "string"}, "null"),
    "delete_group_tag": ({"group_class": "integer", "name": "string"}, "null"),
    "get_group_honor_info": (GROUP | {"type?": "string"}, "honors"),
    "get_group_info_ex": (GROUP | {"no_cache?": "boolean"}, "group"),
    "get_group_detail_info": (GROUP | {"no_cache?": "boolean"}, "group"),
    "set_essence_msg": (MESSAGE, "null"),
    "delete_essence_msg": (MESSAGE, "null"),
    "_del_group_notice": (GROUP | {"notice_id": "string"}, "null"),
    "_send_group_notice": (
        GROUP
        | {
            "content": "string",
            "image?": "string",
            "pinned?": "boolean",
            "send_to_new_members?": "boolean",
            "is_show_edit_card?": "boolean",
            "popup?": "boolean",
            "confirm_required?": "boolean",
        },
        "null",
    ),
}


def schema(action: str, base: dict[str, Any]) -> dict[str, Any]:
    props = base["properties"]
    if action in MARK or action in TODO:
        return obj({"message_ref": REF}, ("message_ref",))
    if action in MESSAGE_LIST:
        return obj({})
    if "person_ref" in props:
        base["required"].append("person_ref")
    if action == "set_group_admin_permissions":
        props["kick_member_per_day"] = {"type": "integer", "enum": DAILY_LIMITS}
        base.update(
            anyOf=[{"required": ["kick_member"]}, {"required": ["recall_member_message"]}],
            **{
                "if": {"required": ["kick_member"], "properties": {"kick_member": {"const": True}}},
                "then": {"required": ["kick_member_per_day"]},
                "else": {"not": {"required": ["kick_member_per_day"]}},
            },
        )
    if action in SETTINGS and not base["required"]:
        base["anyOf"] = [{"required": [k]} for k in props if k != "group_ref"]
    if action == "set_group_special_title":
        props["special_title"] = {
            "type": "string",
            "maxLength": 128,
            "description": "空字符串清空头衔",
        }
    if "group_class" in props:
        props["group_class"] = {"type": "integer", "minimum": 0, "maximum": 4294967295}
    if action == "_send_group_notice":
        props["content"] = TEXT
        props["popup"] = {"type": "boolean", "description": "是否弹窗，默认关闭"}
    return base


def prepare(action: str, p: dict[str, Any], wire: dict[str, Any]) -> None:
    # SL has no dissolve argument. Never drop a positive is_dismiss.
    if action == "set_group_leave" and wire.pop("is_dismiss") is not False:
        raise ScopeError("no_dissolve")
    if action == "set_group_admin_permissions" and (
        not p.keys() & {"recall_member_message", "kick_member"}
        or (p.get("kick_member") is True) != ("kick_member_per_day" in p)
        or "kick_member_per_day" in p
        and p["kick_member_per_day"] not in DAILY_LIMITS
    ):
        raise ScopeError("invalid_admin_limits")
    if action in SETTINGS and not p.keys() - {"group_id"}:
        raise ScopeError("missing_group_setting")
    if action == "_send_group_notice":
        if "image" in p and not cdn_url(p["image"]):
            raise ScopeError("unsupported_resource_origin")
        for k in ("pinned", "is_show_edit_card", "confirm_required"):
            if k in p:
                wire[k] = int(p[k])
        if "popup" in wire:
            wire["tip_window_type"] = int(not wire.pop("popup"))


def valid_result(shape: str, p: dict[str, Any], data: Any) -> bool:
    if shape == "group_messages":
        return isinstance(data, list) and all(
            isinstance(x, dict)
            and type(x.get("message_id")) is int
            and -(2**31) <= x["message_id"] < 2**31
            and x["message_id"] != 0
            and str(x.get("group_id", p["group_id"])) == p["group_id"]
            for x in data
        )
    if not isinstance(data, dict):
        return False
    if shape == "admin_permissions":
        return (
            all(type(data.get(k)) is int and str(data[k]) == p[k] for k in ("user_id", "group_id"))
            and all(k in data and (data[k] is None or type(data[k]) is bool) for k in FLAGS)
            and "kick_member_per_day" in data
            and (
                data["kick_member_per_day"] is None
                or type(data["kick_member_per_day"]) is int
                and data["kick_member_per_day"] >= 0
            )
        )
    if shape == "settings":
        return (
            all(
                type(data.get(k)) is int
                for k in (
                    "add_type",
                    "robot_member_switch",
                    "robot_member_examine",
                    "no_finger_open",
                    "no_code_finger_open",
                )
            )
            and all(
                type(data.get(k)) is bool
                for k in (
                    "allow_member_upload_album",
                    "allow_member_temporary_session",
                    "allow_member_create_group",
                    "new_member_history_visible",
                )
            )
            and data.get("member_invite_policy") in INVITES
            and str(data.get("group_id", p["group_id"])) == p["group_id"]
        )
    if shape == "tags":
        return isinstance(data.get("tags"), list) and all(
            isinstance(t, dict) and isinstance(t.get("name"), str) and type(t.get("type")) is int
            for t in data["tags"]
        )
    if shape == "honors":
        return str(data.get("group_id")) == p["group_id"] and all(
            isinstance(data.get(k), list) and all(isinstance(x, dict) for x in data[k])
            for k in HONORS
        )
    return False


def setting_name(key: str) -> str:
    return {"visible": "new_member_history_visible", "policy": "member_invite_policy"}.get(key, key)


async def observed_group(s: BoundScope, db: Any, action: str, data: Any) -> Any:
    if action in MESSAGE_LIST:
        rows = []
        for item in data[:25]:
            original = (
                await s.read_port.lookup_mid(db, s, str(item["message_id"]))
                if s.read_port
                else None
            )
            if original and not original[0].memory_hidden_at:
                rows.append(
                    {"message_ref": original[0].id, "summary": clean(original[0].text or "")}
                )
        return {"messages": rows, "incomplete": len(rows) < len(data)}
    if action == "get_group_admin_permissions":
        return {k: data[k] for k in (*FLAGS, "kick_member_per_day")}
    if action == "get_group_admin_settings":
        # No answer or free-form verification text in the group context.
        return {
            name: data[name]
            for fields in SETTINGS.values()
            for k in fields
            if (name := setting_name(k.rstrip("?"))) not in {"group_answer", "group_question"}
        }
    if action == "get_group_tags":
        return {"tags": [{"name": clean(t["name"]), "type": t["type"]} for t in data["tags"][:25]]}
    if action == "get_group_honor_info":

        def person(x: dict) -> str:
            return clean(x["nickname"]) if isinstance(x.get("nickname"), str) else ""

        result: dict[str, Any] = {k: [person(x) for x in data[k][:20]] for k in HONORS}
        current = data.get("current_talkative")
        if isinstance(current, dict):
            result["current_talkative"] = person(current)
        return result
    raise ScopeError("unknown_group_read")


READS = {a for a, (_, shape) in CONTRACTS.items() if shape not in {"null", "group"}}


async def readback(c: Any, action: str, p: dict[str, Any]) -> bool:
    from connectors.onebot.business import invoke

    if action in ADMIN_ACCESS:
        query = {k: p[k] for k in ("group_id", "user_id")}
        data = await invoke(c, "get_group_admin_permissions", {k: int(v) for k, v in query.items()})
        return valid_result("admin_permissions", query, data) and all(
            data["receive_verify" if k == "enable" else k] == p[k] for k in p.keys() - query.keys()
        )
    if action in SETTINGS:
        q = {"group_id": p["group_id"]}
        data = await invoke(c, "get_group_admin_settings", {"group_id": int(p["group_id"])})
        return valid_result("settings", q, data) and all(
            data.get(setting_name(k)) == p[k] for k in p.keys() - q.keys()
        )
    if action == "set_group_todo":
        query = {"group_id": p["group_id"]}
        data = await invoke(c, "get_group_todo_list", {"group_id": int(p["group_id"])})
        return valid_result("group_messages", query, data) and any(
            str(x["message_id"]) == p["message_id"] for x in data
        )
    if action in {"add_group_tag", "delete_group_tag"}:
        data = await invoke(c, "get_group_tags", {"group_class": p["group_class"]})
        return valid_result("tags", p, data) and any(
            x["name"] == p["name"] for x in data["tags"]
        ) == (action == "add_group_tag")
    return False
