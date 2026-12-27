"""Keep Qzone native identities and pagination opaque, including across comment threads."""

from __future__ import annotations

from typing import Any

from ling.capabilities.qq_observation import NUM, clean
from ling.capabilities.qq_qzone import LISTS, can_share, chain, ref_prefix
from ling.capabilities.qq_state import BoundScope, ScopeError, remember


def _obj(v: Any) -> dict[str, Any]:
    return v if isinstance(v, dict) else {}


def _text(v: Any) -> str:
    if isinstance(v, list):
        v = "".join(x for part in v[:25] if isinstance(x := _obj(part).get("content"), str))
    return clean(v) if isinstance(v, str) else ""


def _tid(v: Any) -> bool:
    return isinstance(v, str) and 0 < len(v) <= 512 and v.isprintable() and bool(v.strip())


def _comment_id(value: Any) -> bool:
    return _tid(value) or type(value) is int and 0 <= value < 2**53


def _summary(item: dict[str, Any]) -> dict[str, Any]:
    user = _obj(item.get("user")) or _obj(_obj(item.get("cell_user_info")).get("user"))
    common = _obj(item.get("cell_common"))
    result: dict[str, Any] = {}
    if name := _text(item.get("nickname") or item.get("name") or user.get("nick")):
        result["nickname"] = name
    if content := _text(item.get("content") or _obj(item.get("cell_summary")).get("summary")):
        result["content"] = content
    for k in ("time", "comment_num", "like_num", "comment_count", "like_count", "reply_num"):
        n = item.get(k, common.get(k))
        if type(n) is int and n >= 0:
            result[k] = n
    for flag in ("content_complete", "liked", "has_more_replies"):
        if type(item.get(flag)) is bool:
            result[flag] = item[flag]
    if isinstance(item.get("images"), list):
        result["image_count"] = len(item["images"])
    return result


def valid_write(action: str, p: dict[str, Any], data: Any) -> bool:
    if action == "send_qzone_msg":
        return _tid(_obj(data).get("tid"))
    if action == "set_qzone_msg_right":
        return type(_obj(data).get("ugc_right")) is int and data["ugc_right"] == p["ugc_right"]
    if action == "comment_qzone":
        if not _tid(_obj(data).get("comment_id")):
            return False
        if "comment_id" in p:
            return (
                data.get("parent_comment_id") == p["comment_id"]
                and data.get("parent_comment_uin") == p["comment_uin"]
            )
        if "feed_ref" in p:
            return _obj(data.get("comment")).get("id") == data["comment_id"]
        return True
    if "_public_" not in action:
        return data is None
    if not isinstance(data, dict) or data.get("ret_code") not in (None, 0, "0"):
        return False
    key = {
        "set_qzone_public_like": "like",
        "set_qzone_public_comment_like": "like",
        "set_qzone_public_upvote": "upvote",
        "comment_qzone_public_feed": "comment",
        "reply_qzone_public_feed": "reply",
    }.get(action)
    return not key or isinstance(data.get(key), dict)


def _matches(received: Any, requested: Any) -> bool:
    received = _obj(_obj(received).get("union_id"))
    requested = _obj(_obj(requested).get("union_id"))
    shared = [
        k
        for k in ("uf_key", "feed_id", "ugc_id", "serialized_data")
        if received.get(k) and requested.get(k)
    ]
    return bool(shared) and all(received[k] == requested[k] for k in shared)


async def observe(
    db: Any,
    s: BoundScope,
    box: Any,
    action: str,
    data: Any,
    args: dict[str, Any],
    p: dict[str, Any],
    *,
    sl: bool,
) -> dict[str, Any] | None:
    if s.group or not isinstance(data, dict):
        return None
    public = "_public_" in action
    prefix = ref_prefix(sl, public)
    out: dict[str, Any] = {}

    async def bind(dest: dict[str, Any], kind: str, value: Any, **extra: Any) -> None:
        try:
            label = " · ".join(str(dest[k]) for k in ("nickname", "time", "content") if k in dest)
            ref = await remember(
                db,
                s,
                box,
                kind=prefix + kind,
                value={"value": value, "label": label[:160], **extra},
            )
        except ScopeError:
            # A large native object is still readable. Never truncate and replay its identity.
            dest[kind + "_unavailable"] = True
        else:
            dest[kind + "_ref"] = ref

    async def page(next_action: str, cursor: Any, more: Any) -> None:
        if type(more) is bool:
            out["has_more"] = more
        if more is not False and isinstance(cursor, str) and cursor:
            # NapCat can refresh the transfer data and like key when reading
            # detail. The next page is bound to that exact returned reference.
            extra = {"feed_ref": data["feed_ref"]} if "feed_ref" in p else {}
            await bind(out, "cursor", cursor, chain=chain(next_action, args), **extra)

    # Confirmation returns to the reviewer. When the role next reads that same
    # feed, it can retrieve the generated card without creating a second link.
    cards = (
        await _cards(db, s, box)
        if sl
        and action
        in {
            "get_qzone_home_feeds",
            "get_qzone_feed_detail",
            "get_qzone_public_feeds",
        }
        else {}
    )

    async def full(info: dict[str, Any], item: dict[str, Any]) -> None:
        info["shareable"] = can_share(item)
        if not info["shareable"]:
            return
        if not public:
            await bind(info, "full", item)
            if "full_ref" in info:
                info["feed_ref"] = info.pop("full_ref")
        info.update(cards.get(item["cell_common"]["union_id"]["feed_id"], {}))

    if action == "get_qzone_feed_detail":
        feed = _obj(data.get("feed"))
        tid = _obj(_obj(feed.get("cell_common")).get("union_id")).get("feed_id")
        if not isinstance(tid, str) or tid.lower() != p["tid"].lower():
            return None
        out.update(_summary(feed))
        await full(out, feed)
        return out
    if action == "get_qzone_profile":
        if all(isinstance(data.get(k), str) for k in ("name", "description")):
            return {k: clean(data[k]) for k in ("name", "description")}
        return None
    if action == "get_qzone_public_capabilities":
        flags = data
        if not sl:
            results = data.get("results")
            if not isinstance(results, list):
                return None
            matches = [r for r in results if str(_obj(r).get("uin")) == s.receiver]
            if len(matches) != 1:
                return None
            flags = _obj(matches[0].get("entrances"))
        return {
            k: v
            for k, v in flags.items()
            if k in {"public_qzone_entrance_switch", "can_upvote"} and type(v) is bool
        } or None
    if action in LISTS:
        key = "msglist" if action == "get_qzone_msg_list" else "feeds"
        records = data.get(key)
        if not isinstance(records, list) or not all(isinstance(x, dict) for x in records):
            return None
        if sl and key == "msglist":
            if type(data.get("total")) is not int or data["total"] < 0:
                return None
            out["total"] = data["total"]
        else:
            if type(data.get("has_more")) is not bool:
                return None
            await page(action, data.get("next_cursor"), data["has_more"])
        owner = str(p.get("target_uin", s.receiver))
        items = []
        for item in records[:25]:
            info = _summary(item)
            if public or action == "get_qzone_home_feeds":
                common = _obj(item.get("cell_common"))
                if _matches(common, common):
                    if public:
                        await bind(info, "feed", item)
                    if sl:
                        await full(info, item)
                elif action == "get_qzone_home_feeds":
                    return None
            else:
                tid = item.get("tid")
                author = str(
                    item.get("uin" if sl else "user_id")
                    or (owner if sl and key == "msglist" else "")
                )
                if key == "msglist" and author and author != owner:
                    return None
                if NUM.fullmatch(author):
                    info["own"] = author == s.receiver
                if author == s.receiver and _tid(tid):
                    info["tid_ref"] = await remember(
                        db,
                        s,
                        box,
                        kind="sl_zone_post" if sl else "post",
                        value={"value": tid, "label": info.get("content", "")[:160]},
                    )
                if sl and _tid(tid) and NUM.fullmatch(author) and int(author) < 2**53:
                    await bind(
                        info,
                        "feed",
                        {"tid": tid, "target_uin": int(author), "time": info.get("time")},
                    )
                elif not sl and _matches(item.get("feed_ref"), item.get("feed_ref")):
                    await bind(info, "feed", item["feed_ref"])
            if info:
                items.append(info)
        if records and not items:
            return None
        if len(records) > 25:
            out["truncated"] = True
        out[key] = items
        return out

    is_reply = action in {"get_qzone_comment_replies", "get_qzone_public_replies"}
    if public:
        cell = data
        if action == "get_qzone_public_feed_detail":
            cell = _obj(_obj(data.get("feed")).get("feed"))
            if not _matches(cell.get("cell_common"), p["feed"].get("cell_common")):
                return None
            out.update(_summary(cell))
        if is_reply:
            records = data.get("replys")
            await page(action, data.get("reply_attach_info"), data.get("has_more"))
        else:
            records = _obj(cell.get("cell_comment")).get(
                "comments", [] if cell is not data else None
            )
            await page("get_qzone_public_comments", data.get("attach_info"), data.get("has_more"))
    else:
        if sl:
            if data.get("tid") != p["tid"]:
                return None
        elif not _matches(data.get("feed_ref"), p["feed_ref"]):
            return None
        if is_reply and str(data.get("comment_id")) != str(p["comment"]["id"]):
            return None
        records = data.get("replies" if is_reply else "comments")
        out.update(_summary(data))
        if action == "get_qzone_msg_detail":
            if not sl:
                await page(
                    "get_qzone_comment_list",
                    data.get("comment_next_cursor"),
                    data.get("comment_has_more"),
                )
        else:
            await page(action, data.get("next_cursor"), data.get("has_more"))

    if not isinstance(records, list) or not all(isinstance(x, dict) for x in records):
        return None
    items = []
    for item in records[:25]:
        info = _summary(item)
        key = "reply" if is_reply else "comment"
        raw = _obj(item.get(key)) if not sl and not public and key in item else item
        if sl and not public:
            if (
                _tid(raw.get("comment_id"))
                and type(raw.get("uin")) is int
                and 0 < raw["uin"] < 2**53
            ):
                await bind(
                    info,
                    "comment",
                    {"comment_id": raw["comment_id"], "uin": raw["uin"]},
                    parent=args["feed_ref"],
                )
        elif (not is_reply or public) and _comment_id(raw.get("id")):
            await bind(info, key, raw, parent=args["comment_ref" if is_reply else "feed_ref"])
        nested = item.get("replies", item.get("replys"))
        if not is_reply and isinstance(nested, list):
            inline = []
            for reply in nested[:10]:
                if not isinstance(reply, dict):
                    continue
                view = _summary(reply)
                if public and "comment_ref" in info and _comment_id(reply.get("id")):
                    await bind(view, "reply", reply, parent=info["comment_ref"])
                if view:
                    inline.append(view)
            info["replies"] = inline
            if len(nested) > 10:
                info["replies_truncated"] = True
        if info:
            items.append(info)
    if records and not items:
        return None
    if len(records) > 25:
        out["truncated"] = True
    out["replies" if is_reply else "comments"] = items
    return out


async def _cards(db: Any, s: BoundScope, box: Any) -> dict[str, dict[str, Any]]:
    from sqlalchemy import select

    from ling.capabilities.qq_state import QQBoundReference as Ref
    from ling.capabilities.qq_state import ScopeError, get_ref
    from ling.infra.models import utcnow

    cards = {}
    for ref in await db.scalars(
        select(Ref.id)
        .where(
            Ref.actor == s.actor,
            Ref.instance == s.db_instance,
            Ref.receiver == s.receiver,
            Ref.window_id == s.window_id,
            Ref.subject == s.subject,
            Ref.kind == "sl_zone_card",
            Ref.expires > utcnow(),
            Ref.target == s.target,
        )
        .order_by(Ref.expires)
    ):
        try:
            value, _ = await get_ref(db, s, box, ref, {"sl_zone_card"}, target=s.target)
        except ScopeError:
            continue
        cards[value["feed_id"]] = {"card_ref": ref, "share_notice": value["notice"]}
    return cards


async def share_card(
    db: Any, s: BoundScope, box: Any, feed: dict[str, Any], data: Any
) -> dict[str, Any] | None:
    from ling.capabilities.qq_resources import validate_zone_card

    if not isinstance(data, dict) or type(data.get("requires_confirmation")) is not bool:
        return None
    raw = data.get("ark")
    notice = data.get("notice")
    if not validate_zone_card(raw) or notice is not None and not isinstance(notice, str):
        return None
    # Never truncate or discard a required warning and still issue a sendable card.
    if data["requires_confirmation"] and (
        not notice or not notice.strip() or clean(notice) != notice
    ):
        return None
    warning = "分享后可能公开动态内容和作者 QQ 号。" + (clean(notice) if notice else "")
    info = _summary(feed)
    label = " · ".join(str(info[k]) for k in ("nickname", "content") if k in info)
    ref = await remember(
        db,
        s,
        box,
        kind="sl_zone_card",
        value={
            "value": raw,
            "feed_id": feed["cell_common"]["union_id"]["feed_id"],
            "label": label[:160],
            "notice": warning,
        },
    )
    return {"card_ref": ref, "share_notice": warning, "requires_confirmation": True}
