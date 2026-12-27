"""Opt-in QQ contact observations and SnowLuma address book operations."""

from __future__ import annotations

from typing import Any

from ling.capabilities.qq_observation import NUM, clean, observe_data, request_items
from ling.capabilities.qq_state import BoundScope, ScopeError, get_ref, keybox, remember

LIKERS = "qq_profile_like_people"
REVIEW_DOUBT = "qq_contacts_review_doubt"
EXCLUSIVE = {
    "_get_friend_dress": ("R", "资料.查看好友当前装扮", "只展示装扮类型和名称"),
    "set_friends_category": (
        "W",
        "联系人.移动好友到指定分组",
        "用本人好友列表和已有分组引用，读回核对",
    ),
}
CONTRACTS: dict[str, tuple[dict[str, Any], str]] = {
    "_get_friend_dress": ({"user_id": "string"}, "dress"),
    "get_unidirectional_friend_list": ({}, "one_way"),
    "set_friends_category": ({"uin": "string", "categoryId": "integer"}, "null"),
    "delete_friend": ({"user_id": "string", "block?": "boolean"}, "null"),
    "get_online_clients": ({}, "clients"),
    "set_diy_online_status": (
        {"face_id": "string", "face_type?": "integer", "wording?": "string"},
        "null",
    ),
    "translate_en2zh": ({"words": ["string"]}, "translation"),
    "get_collection_list": ({"category?": "integer", "count?": "integer"}, "collection"),
    "get_group_ignore_add_request": ({}, "inbox"),
    "get_group_ignored_notifies": ({}, "inbox"),
    "get_group_system_msg": (
        {"group_id?": "string", "only_pending?": "boolean", "count?": "integer"},
        "inbox",
    ),
    "get_doubt_friends_add_request": ({"count?": "integer"}, "doubt"),
    "set_doubt_friends_add_request": ({"flag": "string", "approve": "boolean"}, "null"),
    "set_friend_add_request": ({"flag": "string", "approve": "boolean"}, "null"),
    "set_group_add_request": (
        {
            "flag": "string",
            "sub_type": {"enum": ["invite", "add"]},
            "approve": "boolean",
            "reason?": "string",
        },
        "null",
    ),
}
READS = {a for a, (_, shape) in CONTRACTS.items() if shape != "null"} | {
    "get_friends_with_category"
}


def _user(x: Any) -> bool:
    return type(x) in (str, int) and NUM.fullmatch(str(x)) is not None


async def likers(db: Any, s: BoundScope, box: Any, data: Any) -> dict[str, Any] | None:
    """Only the user's own visitors. Grant a pointer for likes, not a contact."""
    vote = data.get("voteInfo") if isinstance(data, dict) else None
    if s.group or not isinstance(vote, dict) or not isinstance(vote.get("userInfos"), list):
        return None
    rows = []
    for item in vote["userInfos"][:20]:
        if (
            not isinstance(item, dict)
            or not _user(item.get("uin"))
            or str(item["uin"]) == s.receiver
        ):
            continue
        who = str(item["uin"])
        name = clean(item["nick"]) if isinstance(item.get("nick"), str) else ""
        row: dict[str, Any] = {
            "nickname": name,
            "person_ref": await remember(db, s, box, kind="profile_liker", value=who),
        }
        for field in ("count", "latestTime"):
            if type(item.get(field)) is int and item[field] >= 0:
                row[field] = item[field]
        rows.append(row)
    return {"visitors": rows, "incomplete": len(rows) < len(vote["userInfos"])}


async def move_friend(db: Any, c: Any, s: BoundScope, args: dict) -> dict:
    if s.group:
        raise ScopeError("personal_contacts")
    friend, _ = await get_ref(db, s, keybox(c), args["person_ref"], {"person"})
    category, _ = await get_ref(
        db, s, keybox(c), args["category_ref"], {"sl_category"}, target=s.target
    )
    return {"uin": str(friend), "categoryId": category["id"]}


def valid_result(shape: str, p: dict[str, Any], data: Any) -> bool:
    if shape in {"one_way", "doubt", "inbox"}:
        if not isinstance(data, list) or not all(isinstance(x, dict) for x in data):
            return False
        if shape == "inbox":
            return all(
                _user(x.get("group_id"))
                and ("group_id" not in p or str(x["group_id"]) == p["group_id"])
                and type(x.get("checked")) is bool
                for x in data
            )
        if shape == "doubt":
            return all(
                _user(x.get("user_id"))
                and isinstance(x.get("uid"), str)
                and 0 < len(x["uid"]) <= 512
                and x["uid"].isprintable()
                and type(x.get("reqTime")) is int
                for x in data
            )
        return all(_user(x.get("uint64_uin", x.get("user_id"))) for x in data)
    if not isinstance(data, dict):
        return False
    if shape == "dress":
        return (
            str(data.get("target_uin")) == p.get("user_id")
            and isinstance(data.get("items"), list)
            and all(
                isinstance(item, dict)
                and isinstance(item.get("kind"), str)
                and isinstance(item.get("name"), str)
                for item in data["items"]
            )
        )
    if shape == "clients":
        return isinstance(data.get("clients"), list) and all(
            isinstance(entry, dict)
            and entry.get("device_kind") in ("电脑", "Pad", "手机", "未知设备")
            and isinstance(entry.get("device_name"), str)
            for entry in data["clients"]
        )
    if shape == "translation":
        words = data.get("words")
        return (
            isinstance(words, list)
            and len(words) == len(p["words"])
            and all(isinstance(x, str) for x in words)
        )
    if shape == "collection":
        search = data.get("collectionSearchList")
        return (
            type(data.get("errCode")) is int
            and data["errCode"] == 0
            and isinstance(search, dict)
            and isinstance(search.get("collectionItemList"), list)
            and all(
                isinstance(x, dict) and isinstance(x.get("summary"), dict)
                for x in search["collectionItemList"]
            )
        )
    return False


async def observe(db: Any, s: BoundScope, box: Any, action: str, data: Any) -> Any:
    if action == "translate_en2zh":
        return {"words": [clean(x) for x in data["words"]]}
    if s.group:
        raise ScopeError("private_contacts_only")
    if action == "get_friends_with_category":
        rows = []
        for category in data[:25]:
            entry = {
                "categoryName": clean(category["categoryName"])
                if isinstance(category.get("categoryName"), str)
                else "",
                "buddyList": await observe_data(
                    db, s, box, action, category["buddyList"], target=s.target
                ),
            }
            number = category.get("categoryId")
            if type(number) is int and 0 <= number < 2**53:
                entry["category_ref"] = await remember(
                    db,
                    s,
                    box,
                    kind="sl_category",
                    value={"id": number, "label": entry["categoryName"]},
                )
            rows.append(entry)
        return rows
    if action == "get_unidirectional_friend_list":
        return [
            {
                "person_ref": await remember(
                    db,
                    s,
                    box,
                    kind="found_person",
                    value=str(x.get("uint64_uin", x.get("user_id"))),
                ),
                "nickname": clean(x["nickname"]) if isinstance(x.get("nickname"), str) else "",
            }
            for x in data[:25]
        ]
    if action == "_get_friend_dress":
        return {
            "items": [
                {"kind": clean(item["kind"]), "name": clean(item["name"])}
                for item in data["items"][:25]
            ]
        }
    if action == "get_online_clients":
        return {
            "clients": [
                {"kind": item["device_kind"], "name": clean(item["device_name"])}
                for item in data["clients"][:25]
            ]
        }
    if action == "get_collection_list":
        items = []
        for item in data["collectionSearchList"]["collectionItemList"][:25]:
            summary = {}
            for name, part in item["summary"].items():
                if name in (
                    "textSummary",
                    "linkSummary",
                    "gallerySummary",
                    "audioSummary",
                    "fileSummary",
                    "videoSummary",
                    "locationSummary",
                    "richMediaSummary",
                ) and isinstance(part, dict):
                    summary[name] = {
                        k: clean(txt)
                        for k in ("title", "content", "text", "desc", "name")
                        if isinstance((txt := part.get(k)), str)
                    }
            items.append(summary)
        return {"items": items}
    if action == "get_doubt_friends_add_request":
        rows = []
        for entry in data[:25]:
            # This handler uses the opaque uid as a decision token. Bind it to
            # this provider and the original request time, never to a typed QQ number.
            actor = str(entry["user_id"])
            value = {
                "type": "sl_doubt",
                "applicant": actor,
                "group": "",
                "flag": entry["uid"],
                "time": entry["reqTime"],
            }
            ref = await remember(
                db,
                s.for_account(),
                box,
                kind="req_sl_doubt",
                value=value,
                target=actor,
                event_key=f"{entry['uid']}:{entry['reqTime']}",
                ttl=86400,
            )
            try:
                await get_ref(db, s, box, ref, {"req_sl_doubt"}, account_request=True)
            except ScopeError:
                continue
            item = {"request_ref": ref}
            item.update(
                {
                    k: clean(entry[k])
                    for k in ("nick", "msg", "reason")
                    if isinstance(entry.get(k), str)
                }
            )
            rows.append(item)
        return {"requests": rows}
    if action in {
        "get_group_system_msg",
        "get_group_ignored_notifies",
        "get_group_ignore_add_request",
    }:
        rows = []
        for item in data[:25]:
            row = {
                k: clean(item[k])
                for k in ("group_name", "requester_nick", "invitor_nick", "message")
                if isinstance(item.get(k), str)
            }
            row["checked"] = item["checked"]
            rows.append(row)
        out: dict[str, Any] = {"platform": rows}
        if action == "get_group_system_msg":
            out["authenticated_requests"] = [
                x for x in await request_items(db, s, box) if x["request_type"] != "doubt"
            ]
        return out
    raise ScopeError("unsupported_contact_view")
