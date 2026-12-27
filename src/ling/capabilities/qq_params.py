"""Compile bounded business inputs from the locked connector signatures.

No caller supplies a method, headers, path, arbitrary JSON, binary payload,
account identity, or platform request flag. References are resolved server-side.
"""

from __future__ import annotations

from collections.abc import Iterable
from typing import Any

from jsonschema import Draft202012Validator

READ = frozenset("RF")
NON_BUSINESS = frozenset("IOTZS")
VERSIONS = ("4.18.9", "4.18.28", "4.18.41-local", "4.18.42")
ALIASES = {
    "ArkShareGroup": "send_group_ark_share",
    "ArkSharePeer": "send_ark_share",
    "set_group_sign": "send_group_sign",
    "send_group_msg": "send_msg",
    "send_private_msg": "send_msg",
    "send_group_forward_msg": "send_forward_msg",
    "send_private_forward_msg": "send_forward_msg",
}
SPECIAL = {
    "set_group_add_request": "qq_membership_respond_invite",
    "set_friend_add_request": "qq_contacts_respond_request",
    "set_group_leave": "qq_membership_leave",
    "get_group_system_msg": "qq_membership_list_requests",
}
REQUESTS = {
    "qq_membership_respond_invite": ("set_group_add_request", "invite"),
    "qq_membership_review_applicant": ("set_group_add_request", "add"),
    "qq_contacts_respond_request": ("set_friend_add_request", "friend"),
    "qq_set_doubt_friends_add_request": ("set_doubt_friends_add_request", "doubt"),
    "qq_contacts_review_doubt": ("set_doubt_friends_add_request", "sl_doubt"),
}
READ_ADMIN = {"get_group_shut_list", "get_group_admin_settings", "get_group_admin_permissions"}
AVATARS = {"set_qq_avatar", "set_group_portrait"}
GROUP_ADMIN = READ_ADMIN | {
    "set_group_add_option",
    "set_group_ban",
    "set_group_kick",
    "set_group_kick_members",
    "set_group_name",
    "set_group_portrait",
    "set_group_whole_ban",
    "set_group_admin",
    "set_group_admin_permissions",
    "set_group_admin_receive_verify",
    "set_group_member_invite_policy",
    "set_group_member_permissions",
    "set_group_new_member_history_visibility",
    "set_group_search",
    "set_group_special_title",
    "set_group_robot_add_option",
    "_send_group_notice",
    "_del_group_notice",
    "set_essence_msg",
    "delete_essence_msg",
}
OWNER = {
    "set_group_admin",
    "set_group_special_title",
    "set_group_member_permissions",
    "set_group_admin_permissions",
    "set_group_admin_receive_verify",
}
GLOBAL = {
    "list_filesets",
    "rename_flash_file",
    "delete_flash_file",
    "get_friend_list",
    "get_recent_contact",
    "get_friends_with_category",
    "set_friends_category",
    "_get_friend_dress",
    "get_group_list",
    "get_group_tags",
    "add_group_tag",
    "delete_group_tag",
    "get_group_system_msg",
    "get_group_ignore_add_request",
    "get_group_ignored_notifies",
    "get_online_clients",
    "get_unidirectional_friend_list",
    "get_doubt_friends_add_request",
    "_mark_all_as_read",
    "get_collection_list",
    "create_collection",
    "modify_custom_face",
    "move_custom_face_to_front",
    "send_custom_face",
    "fetch_custom_face",
    "fetch_custom_face_detail",
    "delete_custom_face",
    "add_custom_face",
    "set_custom_face_desc",
    "set_diy_online_status",
    "set_online_status",
    "set_qq_profile",
    "set_qq_avatar",
    "set_self_longnick",
    "delete_friend",
    "set_friend_remark",
    "get_profile_like",
    "set_friend_add_request",
    "set_group_add_request",
    "set_doubt_friends_add_request",
}
TEXT_FIELDS = {
    "content",
    "brief",
    "personal_note",
    "nickname",
    "longNick",
    "group_name",
    "group_question",
    "group_answer",
    "folder_name",
    "name",
    "new_name",
    "remark",
    "card",
    "reason",
    "special_title",
    "text",
    "wording",
    "desc",
    "file_name",
    "model",
    "character",
    "album_name",
}
TEXT = {"type": "string", "minLength": 1, "maxLength": 2000}
# A local message ID is a locator, not authority: it is resolved only through a witnessed
# platform binding from this window. Other object names cannot double as paths or credentials.
REF = {
    "type": "string",
    "maxLength": 96,
    "pattern": "^(?:qr_[a-f0-9]{40}|msg_[a-zA-Z0-9_-]{1,64})$",
}
GROUP_REF: dict[str, object] = {
    "type": "string",
    "pattern": "^qr_[a-f0-9]{40}$",
    "description": "操作当前群时省略。指定群时只填已取得的群引用，不能填消息引用。",
}
NUMBER = {"type": "string", "pattern": "^[1-9][0-9]{3,19}$", "maxLength": 20}
FLAGS = {
    "approve",
    "enable",
    "visible",
    "pinned",
    "confirm_required",
    "set",
    "is_show_edit_card",
    "temp_block",
    "temp_both_del",
    "reject_add_request",
    "reverse_order",
    "no_cache",
    "allow_member_upload_album",
    "allow_member_temporary_session",
    "allow_member_create_group",
}
NUMS = {
    "count": (1, 100),
    "file_count": (1, 100),
    "duration": (0, 2592000),
    "times": (1, 10),
    "start": (0, 100000),
    "event_type": (0, 2),
    "type": (0, 20),
    "tip_window_type": (0, 20),
    "file_index": (0, 500),
    "sex": (0, 2),
    "add_type": (0, 8),
    "policy": (0, 8),
    "visible": (0, 1),
    "chat_type": (0, 5),
    "category": (0, 100),
    "no_code_finger_open": (0, 1),
    "no_finger_open": (0, 1),
    "robot_member_switch": (0, 1),
    "robot_member_examine": (0, 1),
    "battery_status": (0, 100),
    "status": (0, 100000),
    "ext_status": (0, 100000),
    "face_type": (0, 20),
}
HIDDEN = {
    "headers",
    "base64",
    "md5",
    "file_size",
    "auto_escape",
    "upload_file",
    "timeout",
    "phone_number",
    "quick_reply",
    "parse_mult_msg",
    "disable_get_url",
    "reverseOrder",
    "file_retention",
    "src_id",
    "additional_param",
    "file_path",
    "folder_path",
    "thumb_path",
    "chunk_data",
    "chunk_index",
    "total_chunks",
    "expected_sha256",
    "is_complete",
    "reset",
    "verify_only",
    "validitySeconds",
    "busid",
    "is_dismiss",
    "context",
    "operation",
    "message_type",
    "source",
    "news",
    "summary",
    "prompt",
}
# Field → typed witness. Missing witness = no dispatch. Only inputs actually defined in
# the selected action's pinned schema are compiled; these are not arbitrary parameter names.
OBJECTS = {
    "message_id": "message",
    "msg_id": "online_msg",
    "message_seq": "sequence",
    "msg_seq": "sequence",
    "msg_random": "msg_random",
    "user_id": "person",
    "friend_id": "person",
    "target_id": "person",
    "group_id": "group",
    "fileset_id": "fileset",
    "file_id": "file",
    "album_id": "album",
    "batch_id": "batch",
    "lloc": "media",
    "folder_id": "folder",
    "folder": "folder",
    "current_parent_directory": "folder",
    "target_parent_directory": "folder",
    "cookie": "cursor",
    "attach_info": "cursor",
    "notice_id": "notice",
    "res_id": "face",
    "emoji_id": "emoji",
    "emojiId": "emoji",
    "emojiType": "emoji_type",
    "emoji_type": "emoji_type",
    "target_uins": "person",
    "button_id": "button",
    "bot_appid": "app",
    "callback_data": "callback",
    "element_id": "element",
    "bus_id": "bus",
    "face_id": "emoji",
    "package_id": "emoji_package",
    "stream_id": "stream",
    "tid": "post",
    "url": "url",
    "share_code": "share_code",
    "id": "item",
    "file": "resource",
    "image": "resource",
    "files": "resource",
    "images": "resource",
    "rawData": "collection_object",
}


def wire(action: str) -> str:
    action = ALIASES.get(action, action)
    return SPECIAL.get(action, "qq_" + action.lstrip(".").lstrip("_").lower())


def obj(props: dict[str, Any], req: Iterable[str] = ()) -> dict[str, Any]:
    return {
        "type": "object",
        "additionalProperties": False,
        "properties": props,
        "required": list(req),
    }


def arr(item: dict[str, Any]) -> dict[str, Any]:
    return {"type": "array", "items": item, "minItems": 1, "maxItems": 20, "uniqueItems": True}


def bound(name: str, types: Any) -> dict[str, Any]:
    if name == "ugc_right":
        from ling.capabilities.qq_qzone import RIGHT

        return RIGHT
    if name == "out_format":
        return {"type": "string", "enum": ["mp3", "amr", "wma", "m4a", "spx", "ogg", "wav", "flac"]}
    if name == "words":
        return arr({**TEXT, "maxLength": 120})
    if (
        isinstance(types, dict)
        and "one" in types
        and all(isinstance(x, str) and x.startswith('="') for x in types["one"])
    ):
        return {"type": "string", "enum": [x[2:-1] for x in types["one"]]}
    if isinstance(types, dict) and "enum" in types:
        return {"type": "string", "enum": types["enum"]}
    if name == "chunk_size":
        return {"type": "integer", "minimum": 8192, "maximum": 131072}
    if name == "type" and types == "string":
        return {
            "type": "string",
            "enum": ["all", "talkative", "performer", "legend", "strong_newbie", "emotion"],
        }
    if name == "need_short_url":
        return {"type": "boolean"}
    if name in FLAGS:
        return {"type": "boolean"}
    if name in NUMS:
        low, high = NUMS[name]
        return {"type": "integer", "minimum": low, "maximum": high}
    if name in TEXT_FIELDS:
        return {**TEXT, "maxLength": 2000 if name in {"text", "content"} else 128}
    if types == "boolean":
        return {"type": "boolean"}
    if types in ("number", "integer"):
        return {"type": "integer", "minimum": 0, "maximum": 10000}
    return REF


def field_plan(
    action: str, types: dict[str, Any]
) -> dict[str, tuple[str, str, dict[str, Any], bool]]:
    """Business input → (platform field, resolver, schema, required)."""
    raw = types.get("fields", {})
    result: dict[str, tuple[str, str, dict[str, Any], bool]] = {}
    for raw_key, field_type in raw.items():
        key = raw_key.rstrip("?")
        if key in HIDDEN or key == "flag":
            continue
        required = not raw_key.endswith("?")
        if key == "group_id":
            result["group_ref"] = (key, "group", GROUP_REF, False)
        elif key in {"user_id", "friend_id", "target_id"}:
            many = isinstance(field_type, list)
            result["people_refs" if many else "person_ref"] = (
                key,
                "person",
                arr(REF) if many else REF,
                many,
            )
        elif key in OBJECTS:
            family = OBJECTS[key]
            if key == "file" and action in {
                "get_file",
                "get_image",
                "get_record",
                "download_file_stream",
                "download_file_record_stream",
                "download_file_image_stream",
            }:
                family = "file"
            if key in {"id", "ids"} and action == "delete_custom_face":
                family = "face"
            if key == "id" and action == "get_forward_msg":
                family = "forward"
            if key == "message_id" and action == "get_forward_msg":
                continue
            many = isinstance(field_type, list) or key in {"target_uins", "images", "files"}
            alias = {
                "user_id": "person",
                "rawData": "source",
                "file": "resource" if family == "resource" else "file",
                "url": "link",
                "image": "resource",
                "group_id": "group",
                "message_id": "message",
                "cookie": "cursor",
                "id": family,
            }.get(key, key)
            if alias.endswith("_id"):
                alias = alias[:-3]
            result[alias + ("_refs" if many else "_ref")] = (
                key,
                family,
                arr(REF) if many else REF,
                required,
            )
        else:
            schema = bound(key, field_type)
            result[key] = (key, "" if schema != REF else key, schema, required)
    return result


def plan_schema(action: str, types: dict[str, Any], tool_id: str) -> dict[str, Any]:
    from ling.capabilities import qq_contacts, qq_expressions, qq_flash
    from ling.capabilities import qq_snowluma_albums as albums
    from ling.capabilities import qq_snowluma_files as files
    from ling.capabilities import qq_snowluma_media as media
    from ling.capabilities import qq_snowluma_streams as streams
    from ling.capabilities.qq_qzone import ACTIONS, plan

    if action in qq_flash.COMMON or (types.get("snowluma") and action in qq_flash.CONTRACTS):
        return qq_flash.schema(action, sl=bool(types.get("snowluma")))
    if types.get("snowluma") and action in streams.CONTRACTS:
        return streams.schema(action)
    if action in media.GROUP_VOICE or (types.get("snowluma") and action in media.CONTRACTS):
        return media.schema(action, sl=bool(types.get("snowluma")))
    if types.get("snowluma") and action in albums.CONTRACTS:
        return albums.schema(action)
    if types.get("snowluma") and action in files.CONTRACTS:
        return files.schema(action)

    if types.get("snowluma") and action in qq_expressions.READS | qq_expressions.FAVORITES:
        return qq_expressions.schema(action)

    if action in ACTIONS:
        return plan(action, types)
    if tool_id == "qq_membership_apply":
        return obj(
            {"group_number": NUMBER, "verification_answer": {**TEXT, "maxLength": 160}},
            ("group_number",),
        )
    if tool_id == qq_contacts.LIKERS:
        return obj(
            {
                "start": bound("start", "integer"),
                "count": {"type": "integer", "minimum": 1, "maximum": 20},
            }
        )
    if action == "set_friends_category":
        return obj({"person_ref": REF, "category_ref": REF}, ("person_ref", "category_ref"))
    if tool_id in REQUESTS:
        props = {"request_ref": REF, "approve": {"type": "boolean"}}
        if types.get("snowluma") and action != "set_group_add_request":
            return obj(props, ("request_ref", "approve"))
        props["remark" if tool_id == "qq_contacts_respond_request" else "reason"] = {
            **TEXT,
            "maxLength": 128,
        }
        return obj(props, ("request_ref", "approve"))
    if action == "get_profile_like":
        return obj(
            {
                "person_ref": {**REF, "description": "不填则查看本账号的名片点赞统计"},
                "start": {**bound("start", "integer"), "default": 0},
                "count": {**bound("count", "integer"), "default": 10},
            }
        )
    if action == "send_like":
        return obj(
            {
                "person_ref": {**REF, "description": "私聊不填则给当前联系人点赞，群内须指定成员"},
                "times": {**bound("times", "integer"), "default": 1},
            }
        )
    if action == "set_group_card":
        return obj(
            {
                "group_ref": GROUP_REF,
                "person_ref": {**REF, "description": "不填则修改自己的群名片"},
                "card": {"type": "string", "maxLength": 128, "description": "空字符串清空群名片"},
            },
            ("card",),
        )
    if action == "set_self_longnick":
        return obj(
            {"longNick": {"type": "string", "maxLength": 128, "description": "空字符串清空签名"}},
            ("longNick",),
        )
    if action == "delete_custom_face":
        return obj({"face_ref": REF}, ("face_ref",))
    if action == "set_custom_face_desc":
        return obj({"face_ref": REF, "desc": {**TEXT, "maxLength": 128}}, ("face_ref", "desc"))
    if action == "get_forward_msg":
        return obj({"forward_ref": REF}, ("forward_ref",))
    if tool_id == "qq_messages_send_attachment":
        return obj(
            {
                "modality": {
                    "type": "string",
                    "enum": ["image", "audio", "video", "file", "face", "card", "link"],
                },
                "resource_ref": REF,
                "destination_ref": REF,
            },
            ("modality", "resource_ref"),
        )
    if tool_id == "qq_messages_reply":
        return obj({"source_message_ref": REF, "text": TEXT}, ("source_message_ref", "text"))
    if action == "send_msg":
        return obj({"text": TEXT, "destination_ref": REF}, ("text",))
    if action == "upload_forward_msg":
        return obj({"source_message_refs": arr(REF)}, ("source_message_refs",))
    if action == "send_tuwen_ark":
        return obj(
            {
                "jump_message_ref": {
                    **REF,
                    "description": "原消息中的公开 HTTPS 链接，不带查询参数和片段",
                },
                "link_index": {
                    "type": "integer",
                    "minimum": 1,
                    "description": "原消息包含多条可用链接时按出现顺序选择，从 1 开始",
                },
                "title": TEXT,
                "desc": TEXT,
                "summary": TEXT,
                "preview_image_ref": {
                    **REF,
                    "description": "仅含一张图片的原消息，封面将随卡片发出",
                },
                "destination_ref": REF,
            },
            ("jump_message_ref", "title", "desc"),
        )
    if action == "send_forward_msg":
        return obj(
            {"source_message_refs": arr(REF), "destination_ref": REF}, ("source_message_refs",)
        )
    if action in {"forward_friend_single_msg", "forward_group_single_msg"}:
        return obj(
            {"source_message_ref": REF, "destination_ref": REF},
            ("source_message_ref", "destination_ref"),
        )
    if action in {
        "set_group_leave",
        "upload_file_stream",
        "create_flash_task",
        "send_online_file",
        "send_online_folder",
        "get_mini_app_ark",
        "click_inline_keyboard_button",
    }:
        if action == "set_group_leave":
            return obj({"group_ref": GROUP_REF})
        if action == "click_inline_keyboard_button":
            return obj({"button_ref": REF}, ("button_ref",))
        if action == "get_mini_app_ark":
            return obj({"card_ref": REF}, ("card_ref",))
        if action == "send_online_folder":
            return obj({"folder_ref": REF, "person_ref": REF}, ("folder_ref",))
        if action == "create_flash_task":
            return obj(
                {"resource_refs": arr(REF), "name": {**TEXT, "maxLength": 64}}, ("resource_refs",)
            )
        return obj(
            {"resource_ref": REF, "person_ref": REF}
            if action == "send_online_file"
            else {"resource_ref": REF},
            ("resource_ref",),
        )
    fields = field_plan(action, types)
    schema = obj({k: v[2] for k, v in fields.items()}, (k for k, v in fields.items() if v[3]))
    if action in AVATARS:
        schema["properties"]["ordinal"] = {
            "type": "integer",
            "minimum": 0,
            "description": "原消息中图片的附件序号，从 0 开始。只有一张图片时可省略",
        }
    if types.get("snowluma"):
        from ling.capabilities import qq_snowluma_groups as groups

        if action in groups.CONTRACTS:
            return groups.schema(action, schema)
    return schema


def valid(schema: dict[str, Any], args: object) -> bool:
    return Draft202012Validator(schema).is_valid(args)


def native_schema(shape: Any) -> dict[str, Any]:
    """Pinned executable schema (business DTOs are intentionally narrower than native shapes)."""
    import json

    if shape == "map":
        return {"type": "object"}
    if isinstance(shape, list):
        return {"type": "array", "items": native_schema(shape[0])}
    if isinstance(shape, dict):
        if "one" in shape:
            return {"anyOf": [native_schema(x) for x in shape["one"]]}
        if "enum" in shape:
            return {"enum": shape["enum"]}
        raw = shape["fields"]
        return {
            "type": "object",
            "additionalProperties": shape.get("open", False),
            "properties": {k.rstrip("?"): native_schema(v) for k, v in raw.items()},
            "required": [k for k in raw if not k.endswith("?")],
        }
    if shape.startswith("="):
        return {"const": json.loads(shape[1:])}
    if shape in {"number", "string", "integer", "boolean", "null"}:
        return {"type": shape}
    return {}
