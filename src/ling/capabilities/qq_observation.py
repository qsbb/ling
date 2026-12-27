"""Decode verified NapCat data into small audience-bound observations and source handles."""

from __future__ import annotations

import re
from datetime import UTC, datetime
from typing import Any
from urllib.parse import urlsplit

from sqlalchemy import select

from ling.capabilities.qq_state import BoundScope, QQBoundReference, ScopeError, get_ref, remember

FIELDS = frozenset(
    [
        "nickname",
        "remark",
        "group_name",
        "group_remark",
        "role",
        "card",
        "title",
        "name",
        "file_name",
        "folder_name",
        "album_name",
        "file_size",
        "size",
        "used_space",
        "total_space",
        "file_count",
        "limit_count",
        "member_count",
        "max_member_count",
        "status",
        "ext_status",
        "age",
        "sex",
        "level",
        "type",
        "time",
        "text",
        "content",
        "brief",
        "join_time",
        "shut_up_timestamp",
        "available",
        "is_online",
        "isFirstPage",
        "isLastPage",
        "has_more",
        "can_at_all",
        "remain_at_all_count_for_group",
        "remain_at_all_count_for_uin",
        "group_all_shut",
        "desc",
        "duration",
        "pinned",
        "display_name",
        "character_name",
        "favoriteInfo",
        "voteInfo",
        "words",
        "translate",
        "target",
        "source",
        "result",
        "ok",
        "count",
        "local_id",
        "isDir",
    ]
)
CONTAINERS = frozenset(
    [
        "data",
        "messages",
        "message",
        "files",
        "folders",
        "album_list",
        "members",
        "groups",
        "friends",
        "sender",
        "users",
        "join_requests",
        "invited_requests",
        "InvitedRequest",
        "categoryList",
        "buddyList",
        "groupItem",
        "notices",
        "records",
        "items",
        "list",
        "category_name",
        "category_id",
        "emoji_like_list",
        "emojiLikesList",
        "faceList",
        "current_talkative",
        "emotion_list",
        "legend_list",
        "performer_list",
        "strong_newbie_list",
        "talkative_list",
        "result_list",
        "online_clients",
        "url_list",
        "media_list",
        "fileList",
        "rich_text",
        "favoriteInfo",
        "voteInfo",
        "words",
    ]
)
FIELDS = FIELDS | {
    "content_sha256",
    "nickName",
    "nick",
    "title",
    "desc",
    "categoryName",
    "model_show",
    "need_pay",
    "reason",
    "read_num",
    "publish_time",
    "fileSize",
    "fileName",
    "character_name",
    "character_id",
    "has_more",
    "groupCode",
    "requester_nick",
    "invitor_nick",
    "checked",
    "words",
    "left",
    "targetText",
    "translateText",
    "textStr",
    "pttText",
    "long_nick",
}
CONTAINERS = CONTAINERS | {
    "collectionSearchList",
    "collectionItemList",
    "author",
    "customFaceList",
    "sendInfo",
    "textItems",
    "characters",
    "variants",
    "feedList",
    "favEmojis",
    "collectionList",
    "groupInfos",
    "albumList",
    "mediaList",
    "groupItem",
    "folderItem",
    "fileItem",
    "emojiInfoList",
    "textList",
    "texts",
    "msgList",
    "groupChats",
}
KINDS = {
    "group_id": "group",
    "user_id": "person",
    "friend_id": "person",
    "sender_id": "person",
    "uin": "person",
    "groupCode": "group",
    "resId": "face",
    "task_id": "task",
    "peerUin": "person",
    "message_id": "message",
    "msg_id": "message",
    "file_id": "file",
    "fileId": "file",
    "folder_id": "folder",
    "folderId": "folder",
    "fileset_id": "fileset",
    "fileSetId": "fileset",
    "lloc": "media",
    "album_id": "album",
    "albumId": "album",
    "batch_id": "batch",
    "batchId": "batch",
    "attach_info": "cursor",
    "cookie": "cursor",
    "message_seq": "sequence",
    "seq": "sequence",
    "msg_seq": "sequence",
    "msg_random": "msg_random",
    "notice_id": "notice",
    "noticeId": "notice",
    "res_id": "face",
    "emoji_id": "emoji",
    "emojiId": "emoji",
    "emoji_type": "emoji_type",
    "emojiType": "emoji_type",
    "elementId": "element",
    "element_id": "element",
    "forward_id": "forward",
    "package_id": "emoji_package",
    "folder": "folder",
    "busid": "bus",
    "file_uuid": "file",
    "fileUuid": "file",
    "stream_id": "stream",
}
RED = re.compile(
    r"(?:https?://|file://|base64://|Bearer\s+|(?:cookie|access_token|authorization)\s*[:=]|/(?:tmp|home|Users|etc)/|[A-Za-z]:[\\/]|data:[^ ]*;base64)",
    re.I,
)
NUM = re.compile(r"^[1-9][0-9]{0,19}$")
MID = re.compile(r"^-?[1-9][0-9]{0,19}$")


def clean(v: str) -> str:
    if RED.search(v) or len(v) > 240 and re.fullmatch(r"[A-Za-z0-9_+/=.-]+", v):
        return "[受限定位信息]"
    return "".join(ch for ch in v[:200] if ch.isprintable())


def cdn_url(v: Any) -> bool:
    if not isinstance(v, str) or len(v) > 3000 or not v.isascii():
        return False
    try:
        u = urlsplit(v)
        host = (u.hostname or "").lower()
        return (
            u.scheme == "https"
            and u.port in (None, 443)
            and not u.username
            and not u.password
            and (
                host
                in {
                    "multimedia.nt.qq.com",
                    "multimedia.qfile.qq.com",
                    "gchat.qpic.cn",
                    "c2cpicdw.qpic.cn",
                    "gxh.vip.qq.com",
                    "grouptalk.c2c.qq.com",
                    "gzc-dfsdown.mail.ftn.qq.com",
                }
                or host.endswith(".qpic.cn")
            )
        )
    except ValueError:
        return False


async def request_items(db: Any, scope: BoundScope, box: Any) -> list[dict[str, str]]:
    q = select(QQBoundReference).where(
        QQBoundReference.actor == scope.actor,
        QQBoundReference.instance == scope.db_instance,
        QQBoundReference.receiver == scope.receiver,
        QQBoundReference.window_id == "",
        QQBoundReference.subject == "",
        QQBoundReference.kind.in_(["req_add", "req_invite", "req_friend", "req_doubt"]),
        QQBoundReference.claimed_by.is_(None),
        QQBoundReference.expires > datetime.now(UTC),
    )
    result = []
    for row in (await db.scalars(q.order_by(QQBoundReference.expires.desc()).limit(30))).all():
        try:
            raw, _ = await get_ref(db, scope, box, row.id, {row.kind}, account_request=True)
        except ScopeError:
            continue  # stale/unreadable original is not an actionable request
        result.append(
            {
                "request_ref": row.id,
                "request_type": row.kind[4:],
                "group": raw["group"],
                "applicant": raw["applicant"],
            }
        )
    return result


def napcat_favorite(item: Any) -> dict[str, str] | None:
    """Resolve the native emoId returned by fetchFavEmojiList, including mapped spellings."""
    if not isinstance(item, dict):
        return None
    ids = [item[k] for k in ("emoId", "emojiId", "emoji_id") if k in item]
    resources = [item[k] for k in ("resId", "res_id") if k in item]
    checksum = item.get("md5")
    if (
        not ids
        or not resources
        or not all(type(x) in (int, str) and re.fullmatch(r"[0-9]{1,16}", str(x)) for x in ids)
        or len({str(x) for x in ids}) != 1
        or int(ids[0]) > 2**53 - 1
        or not all(
            isinstance(x, str) and x.isprintable() and x.strip() and len(x) <= 512
            for x in resources
        )
        or len(set(resources)) != 1
        or not isinstance(checksum, str)
        or not re.fullmatch(r"[A-Fa-f0-9]{32}", checksum)
    ):
        return None
    return {"md5": checksum, "res_id": resources[0], "emoji_id": str(ids[0])}


async def observe_data(
    db: Any,
    scope: BoundScope,
    box: Any,
    action: str,
    value: Any,
    *,
    target: str,
    source: str | None = None,
) -> Any:
    """Only trusted native identifiers become handles. Never publish a signed URL, flag or filesystem path."""
    budget = [75]
    clipped = False

    async def ref(kind: str, v: Any) -> str:
        return await remember(
            db, scope, box, kind=kind, target=target, value=v, source_message=source
        )

    async def walk(x: Any, depth: int = 0, key: str = "") -> Any:
        nonlocal clipped
        if budget[0] <= 0 or depth > 5:
            clipped = True
            return None
        budget[0] -= 1
        if isinstance(x, list):
            rows = []
            for i, t in enumerate(x):
                if i >= 25 or budget[0] <= 0:
                    clipped = True
                    break
                v = await walk(t, depth + 1, key)
                if v is not None:
                    rows.append(v)
            return rows
        if isinstance(x, dict):
            out = {}
            # The platform may return unrelated records. Never create locators for those in a group history/DM.
            if (
                action in {"get_group_msg_history", "get_friend_msg_history", "get_msg"}
                and "message_id" in x
            ):
                if scope.group and str(x.get("group_id") or "") != target:
                    return None
                if not scope.group and (
                    "group_id" in x
                    and x["group_id"]
                    or str(x.get("user_id") or "") not in {scope.receiver, target}
                ):
                    return None
                # Return the original local message id only if current receiver/window has witnessed it.
                # Unlinked backend history is not a model-visible source or a sharable object.
                line = (
                    (await scope.read_port.lookup_mid(db, scope, str(x["message_id"])))
                    if scope.read_port
                    else None
                )
                if not line or line[0].memory_hidden_at is not None:
                    return None
                out = {"message_ref": line[0].id, "summary": clean(line[0].text or "")}
                if x.get("message_seq") and MID.fullmatch(str(x["message_seq"])):
                    out["sequence_ref"] = await remember(
                        db,
                        scope,
                        box,
                        kind="sequence",
                        value=str(x["message_seq"]),
                        target=target,
                        source_message=line[0].id,
                    )
                if action == "get_msg" and scope.group:
                    buttons = await keyboard_objects(db, scope, box, x, line[0].id)
                    if buttons:
                        out["buttons"] = buttons
                return out
            if action == "fetch_custom_face_detail":
                # Favorite IDs have no meaning as global system emoji or contact IDs.
                label = clean(x["desc"]) if isinstance(x.get("desc"), str) else ""
                out["desc"] = label
                if face := napcat_favorite(x):
                    out["face_ref"] = await ref("face_metadata", face | {"label": label})
                if cdn_url(x.get("url")):
                    out["resource_ref"] = await ref("resource", x["url"])
                return out
            for k, v in x.items():
                if scope.group and k in {
                    "remark",
                    "group_remark",
                    "favoriteInfo",
                    "voteInfo",
                    "age",
                    "sex",
                    "long_nick",
                    "area",
                }:
                    continue  # actor-private contact remarks/profile must not become group-visible
                if budget[0] <= 0:
                    clipped = True
                    break
                if k in KINDS and type(v) in (int, str) and 0 < len(str(v)) <= 512:
                    kind = KINDS[k]
                    if (
                        kind in {"group", "person"}
                        and not NUM.fullmatch(str(v))
                        or kind == "message"
                        and not MID.fullmatch(str(v))
                    ):
                        continue
                    # A native message number with no local source is never sufficient for retransmission.
                    if kind == "message":
                        continue
                    if kind in {"group", "person"}:
                        out[k] = str(v)
                    if (
                        kind == "group"
                        and action not in {"get_group_list", "get_recent_contact"}
                        and not (scope.group and str(v) == scope.target)
                    ):
                        kind = "found_group"
                    if kind == "person" and action not in {
                        "get_friend_list",
                        "get_friends_with_category",
                        "get_recent_contact",
                    }:
                        kind = (
                            "member"
                            if action
                            in {
                                "get_group_member_list",
                                "get_group_member_info",
                                "get_group_shut_list",
                                "get_group_signed_list",
                            }
                            else "found_person"
                        )
                    if k == "peerUin" and action == "get_recent_contact":
                        chat_type = str(x.get("chatType") or x.get("chat_type") or "")
                        if chat_type not in {"1", "2", "private", "group"}:
                            continue
                        kind = "group" if chat_type in {"2", "group"} else "person"
                    out[k + "_ref"] = await ref(kind, v)
                elif k in {"url", "file_url", "download_url"} and isinstance(v, str) and cdn_url(v):
                    out["resource_ref"] = await ref("resource", v)
                    out["link_ref"] = await ref("url", v)
                elif k in FIELDS | CONTAINERS:
                    child = await walk(v, depth + 1, k)
                    if child is not None:
                        out[k] = child
            return out
        if isinstance(x, str):
            if cdn_url(x):
                return {"resource_ref": await ref("resource", x)}
            if key in FIELDS:
                return clean(x)
            return None
        return x if type(x) in (int, float, bool) else None

    if action == "get_profile_like":
        if scope.group or not isinstance(value, dict):
            return None
        counts = {}
        for section, keys in (
            ("favoriteInfo", ("total_count", "today_count", "last_time")),
            ("voteInfo", ("total_count", "new_count", "new_nearby_count", "last_visit_time")),
        ):
            info = value.get(section)
            if isinstance(info, dict):
                stats = {k: info[k] for k in keys if type(info.get(k)) is int and info[k] >= 0}
                if stats:
                    counts[section] = stats
        return counts or None
    if action in {"get_file", "get_image", "get_record"} and isinstance(value, dict):
        # Metadata and a completed binary read are separate evidence; no base64 is projected.
        import base64
        import binascii
        import hashlib

        meta = await walk(value)
        raw = value.get("base64")
        if isinstance(raw, str) and 0 < len(raw) <= 1400000:
            try:
                body = base64.b64decode(raw, validate=True)
            except (binascii.Error, ValueError):
                body = b""
            declared = value.get("file_size")
            if body and len(body) <= 1024 * 1024 and str(declared or len(body)) == str(len(body)):
                meta["content_sha256"] = hashlib.sha256(body).hexdigest()
                meta["content_bytes"] = len(body)
                return meta
        if isinstance(meta, dict):
            meta["content_state"] = "metadata_only"
        return meta
    if action in {"send_group_ark_share", "send_ark_share", "get_mini_app_ark"}:
        # A newly created share card is a private object, not a sent message.
        card = value.get("arkMsg", value.get("data", value)) if isinstance(value, dict) else value
        if isinstance(card, (dict, str)) and card:
            return {"card_ref": await ref("share_card", card), "kind": "platform_share_card"}
        return None
    if action == "get_group_share_link":
        from urllib.parse import urlsplit

        v = value.get("url") if isinstance(value, dict) else None
        if isinstance(v, str) and len(v) <= 2048:
            u = urlsplit(v)
            if (
                u.scheme == "https"
                and u.hostname in {"qm.qq.com", "qun.qq.com", "jq.qq.com"}
                and not u.username
                and not u.password
            ):
                return {"link_ref": await ref("group_share", v), "kind": "platform_group_link"}
        return None
    if action == "get_doubt_friends_add_request" and isinstance(value, list):
        for x in value[:30]:
            if (
                isinstance(x, dict)
                and isinstance(x.get("flag"), str)
                and 0 < len(x["flag"]) <= 512
                and NUM.fullmatch(str(x.get("user_id") or x.get("uin") or ""))
            ):
                await remember(
                    db,
                    scope.for_account(),
                    box,
                    kind="req_doubt",
                    event_key=x["flag"],
                    ttl=86400,
                    target=str(x.get("user_id") or x.get("uin")),
                    value={
                        "type": "doubt",
                        "flag": x["flag"],
                        "group": "",
                        "applicant": str(x.get("user_id") or x.get("uin")),
                    },
                )
    if action in {"get_doubt_friends_add_request", "get_group_system_msg"}:
        if scope.group:
            raise ScopeError("private_request_inventory")
        return {
            "platform": await walk(value),
            "authenticated_requests": await request_items(db, scope, box),
        }
    visible = await walk(value)
    if clipped and visible and action in {
        "get_qun_album_list",
        "get_group_album_media_list",
        "get_group_root_files",
        "get_group_files_by_folder",
    }:
        if isinstance(visible, dict):
            visible["incomplete"] = True
        elif isinstance(visible, list):
            visible = {"items": visible, "incomplete": True}
    return visible


async def keyboard_objects(
    db: Any, scope: BoundScope, box: Any, bubble: dict, source: str
) -> list[dict]:
    """Accept only structured, native keyboard segments in the actually opened source.

    A JSON/Markdown/text/XML card resembling a keyboard is not a clickable grant.
    Missing metadata in a NapCat build leaves no handle (never invent a 10086 sequence).
    """
    if (
        not scope.group
        or str(bubble.get("group_id")) != scope.target
        or not NUM.fullmatch(str(bubble.get("message_seq", "")))
    ):
        return []
    segments = bubble.get("message")
    if not isinstance(segments, list):
        return []
    out = []
    for seg in segments[:40]:
        if (
            not isinstance(seg, dict)
            or seg.get("type") != "keyboard"
            or not isinstance(seg.get("data"), dict)
        ):
            continue
        keyboard = seg["data"].get("content")
        if (
            not isinstance(keyboard, dict)
            or not NUM.fullmatch(str(keyboard.get("app_id", "")))
            or not isinstance(keyboard.get("rows"), list)
        ):
            continue
        for row in keyboard["rows"][:5]:
            if not isinstance(row, dict) or not isinstance(row.get("buttons"), list):
                continue
            for b in row["buttons"][:5]:
                if not isinstance(b, dict):
                    continue
                action = b.get("action")
                rid = b.get("render_data")
                key = b.get("id")
                if (
                    not isinstance(action, dict)
                    or not isinstance(rid, dict)
                    or action.get("type") != 1
                    or type(action.get("type")) is not int
                ):
                    continue
                if not isinstance(key, str) or not re.fullmatch(r"[a-zA-Z0-9_-]{1,80}", key):
                    continue
                callback = action.get("data")
                if not isinstance(callback, str) or len(callback) > 256:
                    continue
                permission = action.get("permission")
                if not isinstance(permission, dict) or permission.get("type") not in {0, 2}:
                    continue
                if permission["type"] == 0 and scope.receiver not in [
                    str(i) for i in permission.get("specify_user_ids", [])
                ]:
                    continue
                v = dict(
                    group_id=scope.target,
                    bot_appid=str(keyboard["app_id"]),
                    msg_seq=str(bubble["message_seq"]),
                    button_id=key,
                    callback_data=callback,
                )
                ref = await remember(db, scope, box, kind="button", value=v, source_message=source)
                out.append({"button_ref": ref, "label": clean(str(rid.get("label") or "QQ 按钮"))})
    return out
