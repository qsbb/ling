"""Group albums: use the native album and media page together, never guessed IDs."""

from __future__ import annotations

from typing import Any

from connectors.onebot.business import invoke

from ling.capabilities.qq_observation import NUM, cdn_url, clean
from ling.capabilities.qq_params import GROUP_REF, REF, TEXT, obj
from ling.capabilities.qq_state import BoundScope, ScopeError, get_ref, keybox, remember

_ALBUM = {"group_id": "string", "album_id": "string"}
_MEDIA = _ALBUM | {"lloc": "string"}
_UPLOAD = _ALBUM | {"album_name": "string", "file": "string"}
LIKES = {"set_group_album_media_like": 0, "cancel_group_album_media_like": 1}
UPLOADS = {"upload_image_to_qun_album", "upload_video_to_qun_album"}
ALBUMS = "get_qun_album_list"
MEDIA = "get_group_album_media_list"
COMMENT = "do_group_album_comment"
READS = {ALBUMS, MEDIA}
CONTRACTS: dict[str, tuple[dict[str, Any], str]] = {
    ALBUMS: ({"group_id": "string", "attach_info?": "string"}, "albums"),
    MEDIA: (_ALBUM | {"attach_info?": "string"}, "media"),
    COMMENT: (_MEDIA | {"content": "string"}, "comment"),
    **{k: (_MEDIA | {"batch_id": "string"}, "like") for k in LIKES},
    "del_group_album_media": (_MEDIA, "deleted"),
    "upload_image_to_qun_album": (_UPLOAD, "null"),
    "upload_video_to_qun_album": (_UPLOAD, "video"),
}


def schema(action: str) -> dict:
    props = {"group_ref": GROUP_REF}
    required = []
    if action in READS:
        props["cursor_ref"] = REF
    if action in UPLOADS or action == MEDIA:
        required.append("album_ref")
    if action in UPLOADS:
        required.append("resource_ref")
    if action not in READS | UPLOADS:
        required.append("media_ref")
    for k in required:
        props[k] = REF
    if action == COMMENT:
        props["content"] = TEXT
        required.append("content")
    return obj(props, required)


def _id(v: Any) -> bool:
    return isinstance(v, str) and bool(v.strip()) and len(v) <= 1024 and v.isprintable()


def valid_result(action: str, p: dict, data: Any) -> bool:
    if action == "upload_image_to_qun_album":
        return data is None
    if not isinstance(data, dict):
        return False
    if action in READS:
        albums = action == ALBUMS
        rows = data.get("album_list" if albums else "mediaList")
        cursor = data.get("attach_info" if albums else "nextAttachInfo")
        if not (
            isinstance(rows, list)
            and all(isinstance(x, dict) for x in rows)
            and isinstance(cursor, str)
            and len(cursor.encode()) <= 4096
            and (not cursor or cursor != p.get("attach_info"))
        ):
            return False
        if albums:
            return (
                type(data.get("has_more")) is bool
                and (not data["has_more"] or bool(cursor))
                and all(
                    _id(x.get("album_id"))
                    and isinstance(x.get("name"), str)
                    and len(x["name"]) <= 512
                    for x in rows
                )
                and len({x["album_id"] for x in rows}) == len(rows)
            )
        return True
    if action == COMMENT:
        user = data.get("user")
        content = data.get("content")
        return (
            _id(data.get("id"))
            and isinstance(user, dict)
            and NUM.fullmatch(str(user.get("uin"))) is not None
            and isinstance(content, list)
            and all(isinstance(x, dict) and isinstance(x.get("content"), str) for x in content)
            and "".join(x["content"] for x in content) == p["content"]
        )
    if action in LIKES:
        status = data.get("status")
        cell = data.get("id")
        head = f"421_1_0_{p['group_id']}|{p['album_id']}|"
        return (
            (status is None or (type(status) is int and status == LIKES[action]))
            and (cell is None or cell == head + p["batch_id"] + "^||^" + head + p["lloc"] + "^||^0")
            and set(data) <= {"id", "status"}
        )
    if action == "del_group_album_media":
        return data.get("success") is True
    return action == "upload_video_to_qun_album" and _id(data.get("id"))


def _media(row: dict) -> tuple[dict, Any] | None:
    image, video = row.get("image"), row.get("video")
    if isinstance(video, dict) and _id(video.get("id")):
        key = video["id"]
        kind = "video"
        url = video.get("url")
        picture = video.get("cover")
    elif isinstance(image, dict) and _id(image.get("lloc")):
        key = image["lloc"]
        kind = "image"
        original = image.get("defaultUrl")
        url = original.get("url") if isinstance(original, dict) else None
        picture = image
    else:
        return None
    name = picture.get("name") if isinstance(picture, dict) else None
    item = {"kind": kind, "key": key, "name": clean(name) if isinstance(name, str) else ""}
    if NUM.fullmatch(str(row.get("batchId"))) and int(row["batchId"]) < 2**64:
        item["batch"] = str(row["batchId"])
    if NUM.fullmatch(str(row.get("uploadTime"))):
        item["time"] = str(row["uploadTime"])
    return item, url


async def observe(
    db: Any, s: BoundScope, box: Any, action: str, args: dict, p: dict, data: dict
) -> dict:
    group = p["group_id"]
    album_id = p.get("album_id")
    items = []
    out: dict[str, Any] = {}
    if action == ALBUMS:
        rows = data["album_list"]
        cursor = data["attach_info"] if data["has_more"] else ""
        for album in rows:
            raw = {"id": album["album_id"], "name": album["name"], "page": p.get("attach_info", "")}
            entry: dict[str, Any] = {
                "name": clean(raw["name"]),
                "album_ref": await remember(db, s, box, kind="sl_album", target=group, value=raw),
            }
            for k in ("upload_number", "last_upload_time", "create_time"):
                if (
                    isinstance(album.get(k), str)
                    and album[k].isascii()
                    and album[k].isdigit()
                    and len(album[k]) <= 20
                ):
                    entry[k] = album[k]
            items.append(entry)
        out["albums"] = items
    else:
        album, _ = await get_ref(db, s, box, args["album_ref"], {"sl_album"}, target=group)
        rows = data["mediaList"]
        cursor = data["nextAttachInfo"]
        for row in rows:
            parsed = _media(row)
            if parsed is None:
                continue
            item, url = parsed
            raw = item | {
                "album_id": album_id,
                "album": clean(album["name"]),
                "page": p.get("attach_info", ""),
            }
            entry = {k: item[k] for k in ("kind", "name", "time") if k in item}
            entry["media_ref"] = await remember(
                db, s, box, kind="sl_media", target=group, value=raw
            )
            entry["can_react"] = "batch" in item
            if cdn_url(url):
                entry["resource_ref"] = await remember(
                    db,
                    s,
                    box,
                    kind="sl_asset",
                    value={
                        "url": url,
                        "label": f"群 {group} · 相册 {raw['album']} · {item['name'] or item['kind']}",
                    },
                )
            items.append(entry)
        out.update(media=items, incomplete=len(items) != len(rows))
    if cursor:
        out["cursor_ref"] = await remember(
            db,
            s,
            box,
            kind="sl_album_cursor",
            target=group,
            value={"album_id": album_id, "page": cursor},
        )
    return out


async def parameters(
    db: Any, c: Any, s: BoundScope, action: str, args: dict
) -> tuple[dict[str, Any], str, str | None]:
    from ling.capabilities.qq_objects import selected_group, source_value

    box = keybox(c)
    target = await selected_group(db, s, box, args)
    p = {"group_id": target}
    if "album_ref" in args:
        album, _ = await get_ref(db, s, box, args["album_ref"], {"sl_album"}, target=target)
        p["album_id"] = album["id"]
    if "cursor_ref" in args:
        cursor, _ = await get_ref(
            db, s, box, args["cursor_ref"], {"sl_album_cursor"}, target=target
        )
        if cursor["album_id"] != p.get("album_id"):
            raise ScopeError("wrong_album_page")
        p["attach_info"] = cursor["page"]
    if action in UPLOADS:
        page = {"group_id": int(target), "attach_info": album["page"]}
        current = await invoke(c, ALBUMS, page)
        if not (
            valid_result(ALBUMS, page, current)
            and album["name"].strip()
            and any(
                x["album_id"] == album["id"] and x["name"] == album["name"]
                for x in current["album_list"]
            )
        ):
            raise ScopeError("album_changed")
        p["album_name"] = album["name"]
        p["file"] = await source_value(db, s, box, args["resource_ref"], "resource", s.target)
    if "media_ref" in args:
        item, _ = await get_ref(db, s, box, args["media_ref"], {"sl_media"}, target=target)
        p.update(album_id=item["album_id"], lloc=item["key"])
        if action in LIKES:
            if "batch" not in item:
                raise ScopeError("missing_album_batch")
            p["batch_id"] = item["batch"]
        if action == COMMENT:
            p["content"] = args["content"]
        if action == "del_group_album_media":
            # The provider may reuse display names. Match the original media and batch.
            page = {
                "group_id": int(target),
                "album_id": item["album_id"],
                "attach_info": item["page"],
            }
            current = await invoke(c, MEDIA, page)
            if not (
                valid_result(MEDIA, page, current)
                and any(
                    (media := _media(x))
                    and media[0]
                    == {k: v for k, v in item.items() if k not in {"page", "album_id", "album"}}
                    for x in current["mediaList"]
                )
            ):
                raise ScopeError("album_item_changed")
    return p, target, None
