"""QQ expression directory, personal favorites, and per-message reactions."""

from __future__ import annotations

from typing import Any

from ling.capabilities.qq_observation import NUM, cdn_url, clean, napcat_favorite
from ling.capabilities.qq_params import REF, TEXT, obj
from ling.capabilities.qq_state import BoundScope, ScopeError, get_ref, keybox, remember

DIRECTORY = {"fetch_sys_faces", "search_sys_faces", "fetch_face_entity", "fetch_super_face_id"}
FAVORITES = {
    "fetch_custom_face",
    "fetch_custom_face_detail",
    "delete_custom_face",
    "modify_custom_face",
    "add_custom_face",
    "send_custom_face",
    "move_custom_face_to_front",
}
REACTIONS = {"get_msg_emoji_likes", "fetch_emoji_like"}
READS = DIRECTORY | REACTIONS | {"fetch_custom_face", "fetch_custom_face_detail"}
SYSTEM_ID = {"type": "integer", "minimum": 0, "maximum": 999999, "description": "QQ 系统表情编号"}
OFFSET = {
    "type": "integer",
    "minimum": 0,
    "maximum": 2**53 - 22,
    "description": "从结果的第几项开始，首项为 0",
}
COUNT = {"type": "integer", "minimum": 1, "maximum": 20}


def schema(action: str) -> dict[str, Any]:
    if action in {"fetch_super_face_id", "fetch_face_entity"}:
        return obj({"face_id": SYSTEM_ID}, ("face_id",))
    if action == "fetch_sys_faces":
        return obj({"offset": OFFSET, "count": COUNT})
    if action == "search_sys_faces":
        return obj(
            {"query": {**TEXT, "maxLength": 128}, "offset": OFFSET, "count": COUNT}, ("query",)
        )
    if action in {"fetch_custom_face", "fetch_custom_face_detail"}:
        return obj({"count": COUNT, "offset": OFFSET})
    if action == "fetch_emoji_like":
        return obj(
            {"message_ref": REF, "emoji_ref": REF, "count": COUNT, "cursor_ref": REF},
            ("message_ref", "emoji_ref"),
        )
    if action == "get_msg_emoji_likes":
        return obj({"message_ref": REF}, ("message_ref",))
    if action == "add_custom_face":
        return obj({"resource_ref": REF}, ("resource_ref",))
    if action == "modify_custom_face":
        return obj(
            {"face_ref": REF, "desc": {"type": "string", "maxLength": 128}}, ("face_ref", "desc")
        )
    if action == "send_custom_face":
        return obj({"face_ref": REF, "destination_ref": REF, "reply_ref": REF}, ("face_ref",))
    return obj({"face_ref": REF}, ("face_ref",))


async def parameters(
    db: Any, c: Any, s: BoundScope, action: str, args: dict[str, Any]
) -> tuple[dict[str, Any], str, str | None]:
    from ling.capabilities.qq_objects import source_value, witnessed

    box = keybox(c)
    target = s.target
    if action in DIRECTORY:
        return {k: args[k] for k in ("query", "face_id") if k in args}, target, None
    if action in REACTIONS:
        if not s.group:
            raise ScopeError("group_reaction_only")
        msg, mid = await witnessed(db, s, args["message_ref"])
        p: dict[str, Any] = {"message_id": mid}
        if action == "fetch_emoji_like":
            emoji = await source_value(db, s, box, args["emoji_ref"], "emoji", s.target)
            p.update(emojiId=str(emoji), count=args.get("count", 10))
            if "cursor_ref" in args:
                cursor, _ = await get_ref(
                    db, s, box, args["cursor_ref"], {"sl_reaction_page"}, target=target
                )
                if (cursor["mid"], cursor["emoji"]) != (mid, p["emojiId"]):
                    raise ScopeError("reaction_page_mismatch")
                p["cookie"] = cursor["next"]
        return p, target, msg.id
    if s.group:
        raise ScopeError("personal_collection")
    if action in {"fetch_custom_face", "fetch_custom_face_detail"}:
        # Only prefix reads exist. One extra item tells the caller whether to continue.
        return {"count": args.get("offset", 0) + args.get("count", 10) + 1}, target, None
    if action == "add_custom_face":
        url = await source_value(db, s, box, args["resource_ref"], "resource", target)
        if not cdn_url(url):
            raise ScopeError("unavailable_image")
        return {"file": url}, target, None
    face, _ = await get_ref(db, s, box, args["face_ref"], {"sl_favorite"}, target=target)
    p = {"emoji_id": face["id"]}
    source = None
    if action == "modify_custom_face":
        p["desc"] = args["desc"]
    if action == "send_custom_face":
        dest = "person"
        if "destination_ref" in args:
            target_id, row = await get_ref(db, s, box, args["destination_ref"], {"group", "person"})
            target, dest = str(target_id), row.kind
        p["group_id" if dest == "group" else "user_id"] = target
        if "reply_ref" in args:
            if dest != "person" or target != s.target:
                raise ScopeError("reply_not_current_chat")
            msg, p["reply_to"] = await witnessed(db, s, args["reply_ref"])
            source = msg.id
    return p, target, source


def _face(item: Any) -> bool:
    return (
        isinstance(item, dict)
        and isinstance(item.get("q_sid"), str)
        and 0 < len(item["q_sid"]) <= 64
        and isinstance(item.get("q_des"), str)
        and type(item.get("is_super")) is bool
    )


def _id(x: Any) -> bool:
    return isinstance(x, str) and 0 < len(x) <= 512 and x.isprintable() and bool(x.strip())


def valid_result(action: str, p: dict[str, Any], data: Any) -> bool:
    if action == "fetch_face_entity":
        return _face(data) and data["q_sid"] == str(p["face_id"])
    if action == "fetch_super_face_id":
        return isinstance(data, dict) and type(data.get("is_super")) is bool
    if action == "search_sys_faces":
        return (
            isinstance(data, dict)
            and isinstance(data.get("faces"), list)
            and all(_face(x) for x in data["faces"])
        )
    if action == "fetch_sys_faces":
        return (
            isinstance(data, dict)
            and isinstance(data.get("packs"), list)
            and all(
                isinstance(pack, dict)
                and isinstance(pack.get("pack_name"), str)
                and isinstance(pack.get("emojis"), list)
                and all(_face(x) for x in pack["emojis"])
                for pack in data["packs"]
            )
        )
    if action == "fetch_custom_face":
        return isinstance(data, list) and all(_id(x) for x in data)
    if action == "fetch_custom_face_detail":
        return isinstance(data, list) and all(
            isinstance(x, dict)
            and _id(x.get("emoji_id"))
            and x.get("resId") == x["emoji_id"]
            and isinstance(x.get("desc"), str)
            for x in data
        )
    if action == "get_msg_emoji_likes":
        return isinstance(data, list) and all(
            isinstance(x, dict)
            and _id(x.get("emoji_id"))
            and type(x.get("count")) is int
            and x["count"] >= 0
            and type(x.get("emoji_type")) is int
            and isinstance(x.get("users"), list)
            and all(
                isinstance(person, dict) and NUM.fullmatch(str(person.get("user_id", "")))
                for person in x["users"]
            )
            for x in data
        )
    if action == "fetch_emoji_like":
        return (
            isinstance(data, dict)
            and type(data.get("result")) is int
            and data["result"] == 0
            and type(data.get("isLastPage")) is bool
            and isinstance(data.get("emojiLikesList"), list)
            and all(
                isinstance(x, dict) and NUM.fullmatch(str(x.get("tinyId", "")))
                for x in data["emojiLikesList"]
            )
            and (
                data["isLastPage"]
                or (
                    isinstance(data.get("cookie"), str)
                    and NUM.fullmatch(data["cookie"]) is not None
                    and int(data["cookie"]) > int(p.get("cookie", "0"))
                )
            )
        )
    if action == "add_custom_face":
        return isinstance(data, dict) and _id(data.get("emoji_id"))
    return False


def description_matches(data: Any, p: dict[str, Any], *, sl: bool) -> bool:
    """Only the selected favorite can attest to the requested description."""
    if not isinstance(data, list):
        return False
    if sl:
        if not valid_result("fetch_custom_face_detail", {}, data):
            return False
        matches = [item for item in data if item["emoji_id"] == p["emoji_id"]]
    else:
        matches = [
            item
            for item in data
            if isinstance(item, dict) and p["res_id"] in (item.get("resId"), item.get("res_id"))
        ]
        if len(matches) != 1 or not (face := napcat_favorite(matches[0])):
            return False
        if face["emoji_id"] != p["emoji_id"] or face["md5"].lower() != p["md5"].lower():
            return False
    return len(matches) == 1 and matches[0].get("desc") == p["desc"]


async def observe(
    db: Any,
    s: BoundScope,
    box: Any,
    action: str,
    args: dict[str, Any],
    p: dict[str, Any],
    data: Any,
    source: str | None,
) -> dict[str, Any]:
    async def bind(kind: str, value: Any) -> str:
        return await remember(db, s, box, kind=kind, value=value, source_message=source)

    if action == "fetch_super_face_id":
        return {"is_super": data["is_super"]}
    if action == "fetch_emoji_like":
        result: dict[str, Any] = {
            "users": [
                {"person_ref": await bind("found_person", str(x["tinyId"]))}
                for x in data["emojiLikesList"][: p["count"]]
            ]
        }
        if not data["isLastPage"]:
            result["cursor_ref"] = await bind(
                "sl_reaction_page",
                {
                    "mid": p["message_id"],
                    "emoji": p["emojiId"],
                    "next": data["cookie"],
                },
            )
        return result
    if action == "get_msg_emoji_likes":
        return {
            "reactions": [
                {
                    "emoji_ref": await bind("emoji", x["emoji_id"]),
                    "type": x["emoji_type"],
                    "count": x["count"],
                    "code": clean(x["emoji_id"]) if x["emoji_id"].isdigit() else None,
                }
                for x in data[:20]
            ],
            "truncated": len(data) > 20,
        }
    if action == "fetch_sys_faces":
        data = [(pack["pack_name"], x) for pack in data["packs"] for x in pack["emojis"]]
    elif action == "search_sys_faces":
        data = [("", x) for x in data["faces"]]
    elif action == "fetch_face_entity":
        data = [("", data)]
    start = args.get("offset", 0)
    end = start + args.get("count", 10)
    rows: list[dict[str, Any]] = []
    for entry in data[start:end]:
        if action in FAVORITES:
            ident = entry if isinstance(entry, str) else entry["emoji_id"]
            desc = "" if isinstance(entry, str) else clean(entry["desc"])
            rows.append(
                {
                    "face_ref": await bind("sl_favorite", {"id": ident, "label": desc}),
                    "description": desc,
                }
            )
            continue
        pack, item = entry
        code = item["q_sid"]
        row = {"name": clean(item["q_des"]), "is_super": item["is_super"]}
        if code.isascii() and code.isdigit() and len(code) <= 6:
            row.update(emoji_ref=await bind("emoji", code), face_id=int(code))
        else:
            # SnowLuma also returns Unicode entries. Do not pass them to QQ's numeric face segment.
            row["symbol"] = clean(code)
        if pack:
            row["pack"] = clean(pack)
        rows.append(row)
    return {"faces": rows, "next_offset": end if len(data) > end else None}
