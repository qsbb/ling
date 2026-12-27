"""Private QQ space operations. Resolve native identities only from this window's reads."""

from __future__ import annotations

import json
from typing import Any

from ling.capabilities.qq_observation import NUM
from ling.capabilities.qq_params import REF, TEXT, arr, obj
from ling.capabilities.qq_state import BoundScope, ScopeError, get_ref, keybox

# SnowLuma 2.4.2 uses integer UINs and individual TIDs, not NapCat's native feed_ref.
# This is the subset of each wire shape constructed by the resolver below.
_SL_FIELDS: dict[str, dict[str, Any]] = {
    "get_qzone_home_feeds": {"target_uin?": "integer", "cursor?": "string"},
    "get_qzone_feed_detail": {"tid": "string"},
    "get_qzone_share_ark": {"feed": "map"},
    "get_qzone_profile": {"target_uin?": "integer"},
    "set_qzone_profile": {"name?": "string", "description?": "string"},
    "set_qzone_ban": {"user_id": "integer", "enable": "boolean"},
    "send_qzone_msg": {
        "content": "string",
        "images?": ["string"],
        "ugc_right": "integer",
        "target_uins?": ["integer"],
    },
    "delete_qzone_msg": {"tid": "string"},
    "set_qzone_msg_right": {"tid": "string", "ugc_right": "integer", "target_uins?": ["integer"]},
    "get_qzone_feeds": {"cursor?": "string"},
    "get_qzone_msg_list": {"target_uin?": "integer", "pos?": "integer", "num?": "integer"},
    "get_qzone_msg_detail": {
        "tid": "string",
        "target_uin": "integer",
        "pos?": "integer",
        "num?": "integer",
    },
    "like_qzone": {"tid": "string", "target_uin": "integer", "abstime?": "integer"},
    "unlike_qzone": {"tid": "string", "target_uin": "integer", "abstime?": "integer"},
    "comment_qzone": {
        "tid": "string",
        "target_uin": "integer",
        "content": "string",
        "comment_id?": "string",
        "comment_uin?": "integer",
    },
    "get_qzone_public_capabilities": {},
    "get_qzone_public_feeds": {"cursor?": "string"},
    "get_qzone_public_feed_detail": {"feed": "map"},
    "get_qzone_public_comments": {"feed": "map", "cursor": "string"},
    "get_qzone_public_replies": {"feed": "map", "comment": "map", "cursor?": "string"},
    "comment_qzone_public_feed": {"feed": "map", "content": "string"},
    "reply_qzone_public_feed": {
        "feed": "map",
        "comment": "map",
        "reply?": "map",
        "content": "string",
    },
    "delete_qzone_public_comment": {"feed": "map", "comment": "map"},
    "delete_qzone_public_reply": {"feed": "map", "comment": "map", "reply": "map"},
    "forward_qzone_public_feed": {"feed": "map", "reason?": "string"},
    "set_qzone_public_comment_like": {
        "feed": "map",
        "comment": "map",
        "reply?": "map",
        "enable": "boolean",
    },
    **{
        f"set_qzone_public_{name}": {"feed": "map", "enable": "boolean"}
        for name in ("like", "follow", "upvote")
    },
}
SL_TYPES = {name: {"fields": fields} for name, fields in _SL_FIELDS.items()}
ACTIONS = frozenset(SL_TYPES) | {"get_qzone_comment_list", "get_qzone_comment_replies"}
LISTS = {"get_qzone_msg_list", "get_qzone_feeds", "get_qzone_public_feeds", "get_qzone_home_feeds"}
RIGHT = {
    "type": "integer",
    "enum": [1, 4, 16, 64, 128],
    "description": "1 所有人，4 好友，16 指定好友，64 仅自己，128 排除指定好友。16 和 128 需提供 target_uins_refs。",
}


def plan(action: str, types: dict[str, Any]) -> dict[str, Any]:
    fields = types["fields"]
    if action == "get_qzone_feed_detail":
        return {**obj({"feed_ref": REF, "tid_ref": REF}), "minProperties": 1, "maxProperties": 1}
    if action == "get_qzone_profile":
        return obj({"person_ref": REF})
    if action == "set_qzone_profile":
        return {
            **obj(
                {
                    "name": {"type": "string", "maxLength": 128},
                    "description": {"type": "string", "maxLength": 2000},
                }
            ),
            "minProperties": 1,
        }
    if action == "set_qzone_ban":
        return obj({"person_ref": REF, "enable": {"type": "boolean"}}, ("person_ref", "enable"))
    if action == "delete_qzone_msg":
        return obj({"tid_ref": REF}, ("tid_ref",))
    if action in {"send_qzone_msg", "set_qzone_msg_right"}:
        send = action == "send_qzone_msg"
        props: dict[str, Any] = (
            {"content": TEXT, "images_refs": arr(REF)} if send else {"tid_ref": REF}
        )
        return obj(
            {**props, "ugc_right": RIGHT, "target_uins_refs": arr(REF)},
            ("content" if send else "tid_ref", "ugc_right"),
        )
    if action == "get_qzone_public_capabilities":
        return obj({})
    props = {}
    if action in {"get_qzone_msg_list", "get_qzone_home_feeds"}:
        props["person_ref"] = REF
    required = []
    if action not in LISTS:
        props["feed_ref"] = REF
        required.append("feed_ref")
    if "pos?" in fields and "format?" not in fields and "feed_ref?" not in fields:
        props["pos"] = {"type": "integer", "minimum": 0}
        props["num"] = {"type": "integer", "minimum": 1, "maximum": 25}
    for key in ("comment", "reply", "cursor"):
        name = key + "_ref"
        if key in fields or key + "?" in fields or key == "comment" and action == "comment_qzone":
            props[name] = REF
            if key in fields:
                required.append(name)
    if "enable" in fields or "enable?" in fields:
        props["enable"] = {"type": "boolean"}
        required.append("enable")
    if "content" in fields:
        props["content"] = TEXT
        required.append("content")
    if "reason?" in fields:
        props["reason"] = TEXT
    return obj(props, required)


def audience(args: dict[str, Any]) -> None:
    if "ugc_right" in args and (args["ugc_right"] in {16, 128}) != bool(
        args.get("target_uins_refs")
    ):
        raise ScopeError("qzone_audience_mismatch")


def ref_prefix(sl: bool, public: bool) -> str:
    return ("sl_" if sl else "nc_") + ("public_" if public else "zone_")


def chain(action: str, args: dict[str, Any]) -> list[str]:
    return [action, *(args.get(k, "") for k in ("person_ref", "feed_ref", "comment_ref"))]


async def parameters(
    db: Any, c: Any, s: BoundScope, action: str, args: dict[str, Any], *, sl: bool
) -> dict[str, Any]:
    from ling.capabilities.qq_objects import source_value

    if s.group:
        raise ScopeError("qzone_private_only")
    box = keybox(c)
    audience(args)
    p = {
        k: args[k]
        for k in ("content", "ugc_right", "name", "description", "reason", "enable", "pos", "num")
        if k in args
    }

    async def person(ref: str) -> str | int:
        value, _ = await get_ref(db, s, box, ref, {"person"})
        if not NUM.fullmatch(str(value)) or sl and int(value) >= 2**53:
            raise ScopeError("invalid_person")
        return int(value) if sl else str(value)

    if "person_ref" in args:
        p["user_id" if action == "set_qzone_ban" else "target_uin"] = await person(
            args["person_ref"]
        )
    if "target_uins_refs" in args:
        p["target_uins"] = [await person(ref) for ref in args["target_uins_refs"]]
    if "images_refs" in args:
        p["images"] = [
            await source_value(db, s, box, ref, "resource", s.target) for ref in args["images_refs"]
        ]
    if "tid_ref" in args:
        kind = "sl_zone_post" if sl else "post"
        post, _ = await get_ref(db, s, box, args["tid_ref"], {kind}, target=s.target)
        # Earlier NapCat publication receipts contained just the TID.
        p["tid"] = post["value"] if isinstance(post, dict) else post
    if action == "get_qzone_feed_detail":
        import re

        if "feed_ref" in args:
            item, _ = await get_ref(db, s, box, args["feed_ref"], {"sl_zone_feed"}, target=s.target)
            p["tid"] = item["value"]["tid"]
        if not isinstance(p.get("tid"), str) or not re.fullmatch("[0-9a-fA-F]{24}", p["tid"]):
            raise ScopeError("invalid_qzone_detail_id")
        return p
    if action == "get_qzone_share_ark":
        entry, _ = await get_ref(
            db, s, box, args["feed_ref"], {"sl_zone_full", "sl_public_feed"}, target=s.target
        )
        feed = entry["value"]
        if not can_share(feed):
            raise ScopeError("qzone_feed_not_shareable")
        return {"feed": feed}
    if not sl and action in {"get_qzone_feeds", "get_qzone_msg_list"}:
        p["format"] = "native"
    public = "_public_" in action
    prefix = ref_prefix(sl, public)
    for key, parent in (
        ("feed", ""),
        ("comment", "feed_ref"),
        ("reply", "comment_ref"),
        ("cursor", ""),
    ):
        if key + "_ref" not in args:
            continue
        entry, _ = await get_ref(db, s, box, args[key + "_ref"], {prefix + key}, target=s.target)
        if (
            parent
            and entry["parent"] != args[parent]
            or key == "cursor"
            and entry["chain"] != chain(action, args)
        ):
            raise ScopeError("wrong_qzone_parent")
        v = entry["value"]
        if key == "cursor" and "feed_ref" in entry:
            p["feed_ref"] = entry["feed_ref"]
        if key == "feed" and not public:
            if sl:
                p.update(tid=v["tid"], target_uin=v["target_uin"])
                if action in {"like_qzone", "unlike_qzone"} and v.get("time"):
                    p["abstime"] = v["time"]
            else:
                p["feed_ref"] = v
        elif key == "comment" and sl and not public:
            p.update(comment_id=v["comment_id"], comment_uin=v["uin"])
        else:
            p[key] = v
    if action == "reply_qzone_public_feed":
        # SnowLuma falls back to the parent author when the selected reply has no user.
        user = p.get("reply", p["comment"]).get("user")
        if not isinstance(user, dict) or not (
            NUM.fullmatch(str(user.get("uin")))
            or isinstance(user.get("uid"), str)
            and user["uid"].strip()
        ):
            raise ScopeError("missing_qzone_recipient")
    like_key = None
    if action == "set_qzone_public_comment_like":
        like = p.get("reply", p["comment"]).get("like")
        like_key = like.get("id") or "" if isinstance(like, dict) else ""
    elif action == "set_qzone_public_like":
        like_key = p["feed"]["cell_common"].get("cur_like_key") or ""
    elif action in {"like_qzone", "unlike_qzone"} and not sl:
        like_key = p["feed_ref"].get("like_key") or ""
    if like_key is not None and (not isinstance(like_key, str) or not like_key.strip()):
        raise ScopeError("missing_qzone_like_target")
    if public and "content" in p:
        # The native parser reinterprets a serialized array as rich text.
        try:
            decoded = json.loads(p["content"])
        except (ValueError, RecursionError):
            decoded = None
        if isinstance(decoded, list):
            raise ScopeError("qzone_plain_text_required")
    return p


def can_share(feed: dict[str, Any]) -> bool:
    common, operation = feed.get("cell_common"), feed.get("cell_operation")
    if not isinstance(common, dict) or not isinstance(operation, dict):
        return False
    mask = common.get("operate_mask", 0)
    outside = operation.get("share_outside")
    if (
        type(mask) is not int
        or not 0 <= mask < 2**53
        or mask & (1 << 17)
        or not isinstance(outside, dict)
    ):
        return False
    resource = outside.get("share_access_resource")
    union = common.get("union_id")
    return (
        isinstance(resource, dict)
        and isinstance(union, dict)
        and all(
            isinstance(x, str) and x.strip()
            for x in (
                resource.get("busi_id"),
                resource.get("resource_id"),
                feed.get("cell_feed_transfer"),
                union.get("feed_id"),
            )
        )
    )
