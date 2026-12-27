"""Bind concrete QQ objects before issuing one allowlisted method; no raw packet or arbitrary IO."""

from __future__ import annotations

import re
from typing import Any

from sqlalchemy import select

from ling.capabilities.qq_observation import NUM, cdn_url
from ling.capabilities.qq_params import AVATARS, REQUESTS, field_plan
from ling.capabilities.qq_state import BoundScope, ScopeError, get_ref, keybox
from ling.infra.models import Message, MessageAttachment

RESOURCE_KINDS = {"resource", "sl_asset", "nc_flash_asset"}


async def witnessed(db: Any, s: BoundScope, ref: str) -> tuple[Message, str]:
    if s.read_port is None:
        raise ScopeError("no_bound_source_reader")
    return await s.read_port.witnessed(db, s, ref)


async def attachments(db: Any, s: BoundScope, msg: Message) -> list[MessageAttachment]:
    from datetime import UTC, datetime

    q = select(MessageAttachment).where(
        MessageAttachment.message_id == msg.id,
        MessageAttachment.window_id == s.window_id,
        MessageAttachment.actor_id == s.actor,
        MessageAttachment.platform_ref["receiver"].as_string() == s.receiver,
        MessageAttachment.platform_ref["instance"].as_string() == s.instance,
    )
    now = datetime.now(UTC)
    return [a for a in (await db.scalars(q)).all() if not a.expires_at or a.expires_at > now]


async def source_value(db: Any, s: BoundScope, box: Any, ref: str, kind: str, target: str) -> Any:
    if ref.startswith("msg_"):
        msg, mid = await witnessed(db, s, ref)
        if kind == "message":
            return mid
        if kind == "collection_object" and msg.text:
            return msg.text[:2000]
        candidates = []
        for att in await attachments(db, s, msg):
            p = att.platform_ref or {}
            if (
                kind == "forward"
                and att.kind == "forward"
                and p.get("file_id")
                or kind == "file"
                and att.kind == "file"
                and p.get("file_id")
                or kind == "media_file"
                and att.kind in {"file", "emoji", "image", "video", "audio"}
                and p.get("file_id")
            ):
                candidates.append(p["file_id"])
            elif (
                kind in {"element", "online_msg"}
                and att.kind == "onlinefile"
                and p.get("element_id" if kind == "element" else "msg_id")
            ):
                candidates.append(p["element_id" if kind == "element" else "msg_id"])
            elif kind == "emoji" and att.kind == "emoji" and p.get("element_id"):
                candidates.append(p["element_id"])
            elif kind in {"resource", "url"}:
                url = p.get("url") or p.get("link_url") or p.get("media_ref")
                if cdn_url(url):
                    candidates.append(url)
        if len(candidates) != 1:
            raise ScopeError("no_unique_scoped_asset")
        return candidates[0]
    if kind == "media_file":
        kind = "file"
    kinds = RESOURCE_KINDS if kind == "resource" else {kind}
    v, row = await get_ref(db, s, box, ref, kinds, target=target)
    if row.kind in {"sl_asset", "nc_flash_asset"}:
        v = v["url"]
    if kind in {"resource", "url"} and not cdn_url(v):
        raise ScopeError("unsupported_resource_origin")
    return v


async def avatar_attachment(
    db: Any, s: BoundScope, msg: Message, ordinal: int | None
) -> tuple[MessageAttachment, str]:
    """Use the same attachment selection for operator review and execution."""
    items = [a for a in await attachments(db, s, msg) if ordinal is None or a.ordinal == ordinal]
    # OneBot face segments carry only a system emoji number, not a picture.
    images = [
        a
        for a in items
        if a.kind == "image"
        or (a.kind == "emoji" and (a.platform_ref.get("url") or a.platform_ref.get("media_ref")))
    ]
    selected = images or [a for a in items if a.kind == "file"]
    if len(selected) != 1:
        raise ScopeError("no_unique_scoped_image")
    p = selected[0].platform_ref or {}
    url = p.get("url") or p.get("media_ref")
    if not isinstance(url, str) or not cdn_url(url):
        raise ScopeError("unsupported_resource_origin")
    return selected[0], url


async def avatar_image(
    db: Any, c: Any, s: BoundScope, ref: str, target: str, ordinal: int | None
) -> str:
    """Select a witnessed picture. Untyped file handles require a content check."""
    from ling.domains.media.image_format import sniff_image_mime

    if ref.startswith("msg_"):
        msg, _ = await witnessed(db, s, ref)
        attachment, url = await avatar_attachment(db, s, msg, ordinal)
        if attachment.kind != "file":
            return url
    else:
        if ordinal is not None:
            raise ScopeError("ordinal_requires_message")
        url = await source_value(db, s, keybox(c), ref, "resource", target)
    body, _ = await c.fetch_media(url)
    if not isinstance(body, bytes) or not sniff_image_mime(body):
        raise ScopeError("source_modality_mismatch")
    return url


def validate_resource_label(value: str) -> None:
    # Filenames are labels, not paths. Never let one escape a platform destination.
    if not value.strip() or re.search(r"[/\\:\x00-\x1f]", value) or value in {".", ".."}:
        raise ScopeError("invalid_resource_label")


async def selected_group(db: Any, s: BoundScope, box: Any, args: dict) -> str:
    if ref := args.get("group_ref"):
        raw, _ = await get_ref(db, s, box, ref, {"group"})
        if not NUM.fullmatch(str(raw)) or (s.group and str(raw) != s.target):
            raise ScopeError("wrong_group")
        return str(raw)
    if not s.group:
        raise ScopeError("choose_witnessed_group")
    return s.target


async def parameters(
    db: Any,
    c: Any,
    s: BoundScope,
    action: str,
    name: str,
    args: dict[str, Any],
    types: dict[str, Any],
    op_id: str,
) -> tuple[dict[str, Any], str, str | None]:
    from ling.capabilities import qq_contacts, qq_expressions, qq_flash
    from ling.capabilities import qq_snowluma_albums as albums
    from ling.capabilities import qq_snowluma_files as files
    from ling.capabilities import qq_snowluma_groups as groups
    from ling.capabilities import qq_snowluma_media as media
    from ling.capabilities import qq_snowluma_streams as streams
    from ling.capabilities.qq_params import GROUP_ADMIN

    sl = bool(types.get("snowluma"))
    if action in qq_flash.COMMON or (sl and action in qq_flash.CONTRACTS):
        return await qq_flash.parameters(db, c, s, action, args, sl=sl)
    if sl and action in streams.CONTRACTS:
        return await streams.parameters(db, c, s, action, args)
    if action in media.GROUP_VOICE or (sl and action in media.CONTRACTS):
        return await media.parameters(db, c, s, action, args, sl=sl)
    if types.get("snowluma") and action in albums.CONTRACTS:
        return await albums.parameters(db, c, s, action, args)
    if types.get("snowluma") and action in files.CONTRACTS:
        return await files.parameters(db, c, s, action, args)
    if action == "set_friends_category":
        return await qq_contacts.move_friend(db, c, s, args), s.target, None
    if types.get("snowluma") and action in groups.MARK:
        msg, mid = await witnessed(db, s, args["message_ref"])
        return {"message_id": mid, groups.MARK[action]: s.target}, s.target, msg.id

    if types.get("snowluma") and action in qq_expressions.READS | qq_expressions.FAVORITES:
        return await qq_expressions.parameters(db, c, s, action, args)
    plan = field_plan(action, types)
    box = keybox(c)
    target = s.target
    source = None
    if name in REQUESTS:
        _, kind = REQUESTS[name]
        item, _ = await get_ref(
            db, s, box, args["request_ref"], {"req_" + kind}, account_request=True
        )
        if s.group or item["type"] != kind:
            raise ScopeError("wrong_request_type")
        if kind == "doubt":
            # This native method ignores approve in all locked implementations.
            # Never turn an explicit rejection into a different platform effect.
            raise ScopeError("native_handler_ignores_approve")
        if kind == "sl_doubt":
            from connectors.onebot.business import invoke

            if not types.get("snowluma"):
                raise ScopeError("wrong_request_type")
            # The server uses a per-user uid, not a unique request id.
            # Reject a replacement request even when its applicant is the same.
            inbox = await invoke(c, "get_doubt_friends_add_request", {"count": 100})
            pending = (
                [x for x in inbox if isinstance(x, dict) and x.get("uid") == item["flag"]]
                if isinstance(inbox, list)
                else []
            )
            if (
                len(pending) != 1
                or str(pending[0].get("user_id")) != item["applicant"]
                or pending[0].get("reqTime") != item["time"]
            ):
                raise ScopeError("request_no_longer_current")
        if kind == "add":
            await require_role(c, str(item["group"]), s.receiver)
        # Claim only after all checks. Caller commits this transaction before the external action.
        await get_ref(
            db, s, box, args["request_ref"], {"req_" + kind}, account_request=True, claim=op_id
        )
        p = {"flag": item["flag"], "approve": args["approve"]}
        if types.get("snowluma") and action == "set_group_add_request":
            p["sub_type"] = kind
        k = "remark" if kind == "friend" else "reason"
        if k in args:
            p[k] = args[k]
        return p, item["group"] or item["applicant"], None

    if sl and action == "get_forward_msg" and args["forward_ref"].startswith("qr_"):
        from ling.capabilities.qq_sharing import forward_id

        native, _ = await forward_id(db, s, box, args["forward_ref"])
        return {"id": native}, s.target, None
    if action in {
        "send_tuwen_ark",
        "upload_forward_msg",
        "send_msg",
        "send_forward_msg",
        "forward_group_single_msg",
        "forward_friend_single_msg",
    }:
        dest_kind = "group" if s.group else "person"
        if ref := args.get("destination_ref"):
            v, r = await get_ref(db, s, box, ref, {"group", "person"})
            target, dest_kind = str(v), r.kind
        if (
            not NUM.fullmatch(target)
            or (s.group and (target != s.target or dest_kind != "group"))
            or action == "forward_group_single_msg"
            and dest_kind != "group"
            or action == "forward_friend_single_msg"
            and dest_kind != "person"
        ):
            raise ScopeError("wrong_destination")
        p = {"group_id" if dest_kind == "group" else "user_id": target}
        if action == "send_tuwen_ark":
            from ling.capabilities.qq_sharing import card_fields

            p.update(await card_fields(db, s, args))
            source = args["jump_message_ref"]
        elif name == "qq_messages_send_attachment":
            from ling.capabilities.qq_resources import native_segment

            p["message"] = [await native_segment(db, c, s, args["modality"], args["resource_ref"])]
        elif name == "qq_messages_reply":
            m, mid = await witnessed(db, s, args["source_message_ref"])
            p["message"] = [
                {"type": "reply", "data": {"id": mid}},
                {"type": "text", "data": {"text": args["text"]}},
            ]
            source = m.id
        elif action == "send_msg":
            p["message"] = [{"type": "text", "data": {"text": args["text"]}}]
        elif action in {"send_forward_msg", "upload_forward_msg"}:
            if action == "upload_forward_msg" and not s.group:
                p = {}
            mids = [await witnessed(db, s, ref) for ref in args["source_message_refs"]]
            # The installed TypeBox schema requires nickname/content even for an original-ID
            # node. Its native implementation ignores these empty fields when ID is present.
            p["message"] = [
                {"type": "node", "data": {"id": mid, "nickname": "", "content": []}}
                for _, mid in mids
            ]
        else:
            m, mid = await witnessed(db, s, args["source_message_ref"])
            source = m.id
            p["message_id"] = mid
        return p, target, source

    if action == "delete_custom_face":
        v, _ = await get_ref(db, s, box, args["face_ref"], {"face_metadata"}, target=target)
        return {"res_id": v["res_id"], "md5": v["md5"]}, target, None
    if action == "set_custom_face_desc":
        v, _ = await get_ref(db, s, box, args["face_ref"], {"face_metadata"}, target=target)
        return (
            {
                "md5": v["md5"],
                "res_id": v["res_id"],
                "emoji_id": v["emoji_id"],
                "desc": args["desc"],
            },
            target,
            None,
        )

    if action == "set_group_leave":
        if args.get("group_ref"):
            v, _ = await get_ref(db, s, box, args["group_ref"], {"group"})
            target = str(v)
        elif not s.group:
            raise ScopeError("choose_witnessed_group")
        if s.group and s.target != target:
            raise ScopeError("wrong_group")
        return {"group_id": target, "is_dismiss": name == "qq_membership_dissolve"}, target, None

    if action == "get_mini_app_ark" and args["card_ref"].startswith("msg_"):
        from urllib.parse import urlsplit

        from connectors.onebot.message import CHAT_HTTP_URL

        from ling.capabilities.web_read import PublicWebReadError, _checked_url

        msg, _ = await witnessed(db, s, args["card_ref"])
        urls = set(CHAT_HTTP_URL.findall(msg.text or ""))
        if len(urls) != 1:
            raise ScopeError("no_unique_supported_card")
        try:
            url = str(_checked_url(urls.pop()))
            host = (urlsplit(url).hostname or "").lower()
        except (ValueError, PublicWebReadError):
            raise ScopeError("invalid_card_link") from None
        card_kind = next(
            (
                k
                for k, h in [("bili", "bilibili.com"), ("bili", "b23.tv"), ("weibo", "weibo.com")]
                if host == h or host.endswith("." + h)
            ),
            None,
        )
        if not card_kind:
            raise ScopeError("no_native_card_template")
        return (
            {"type": card_kind, "title": host, "desc": "", "jumpUrl": url, "picUrl": ""},
            target,
            msg.id,
        )
    if action in {"get_mini_app_ark", "click_inline_keyboard_button"}:
        v, _ = await get_ref(
            db,
            s,
            box,
            args["card_ref" if action == "get_mini_app_ark" else "button_ref"],
            {"miniapp" if action == "get_mini_app_ark" else "button"},
            target=target,
        )
        if not isinstance(v, dict):
            raise ScopeError("asset_unavailable")
        if action == "click_inline_keyboard_button" and (
            not s.group or v.get("group_id") != target
        ):
            raise ScopeError("wrong_group")
        return v, target, None

    if action in {
        "send_online_file",
        "send_online_folder",
        "create_flash_task",
        "upload_file_stream",
    }:
        from ling.capabilities.qq_resources import file_plan

        return await file_plan(db, c, s, action, args), target, None

    p = {}
    gp = args.get("group_ref")
    if gp:
        v, _ = await get_ref(
            db,
            s,
            box,
            gp,
            {"group", "found_group"}
            if action in {"get_group_info", "get_group_detail_info"}
            else {"group"},
        )
        target = str(v)
        if s.group and target != s.target:
            raise ScopeError("wrong_group")
    for field, (key, kind, _schema, _required) in plan.items():
        v = args.get(field)
        if kind == "group":
            if gp or s.group:
                p[key] = target
            elif key in types.get("fields", {}):
                raise ScopeError("choose_witnessed_group")
        elif kind == "person":
            if v is not None:
                seq = v if isinstance(v, list) else [v]
                people = []
                for ref in seq:
                    allowed = {"person"}
                    if action == "send_like" and not s.group and not gp:
                        allowed.add("profile_liker")
                    if s.group or gp:
                        allowed.add("member")
                    if action in {"get_stranger_info", "nc_get_user_status"}:
                        allowed.add("found_person")
                    if types.get("snowluma") and action in GROUP_ADMIN:
                        allowed = {"member"}
                    raw, r = await get_ref(db, s, box, ref, allowed)
                    if r.kind == "member" and r.target != target:
                        raise ScopeError("wrong_member_context")
                    if s.group and r.target != target or not NUM.fullmatch(str(raw)):
                        raise ScopeError("wrong_member_context")
                    people.append(str(raw))
                p[key] = people if isinstance(v, list) else people[0]
            elif action == "set_group_card":
                p[key] = s.receiver
            elif (
                not s.group
                and not gp
                and (
                    key in types.get("fields", {})
                    or key in {"friend_id", "user_id"}
                    and action
                    in {
                        "delete_friend",
                        "mark_private_msg_as_read",
                        "mark_msg_as_read",
                        "send_ark_share",
                    }
                )
            ):
                p[key] = s.target
            elif key in types.get("fields", {}):
                raise ScopeError("choose_witnessed_person")
        elif v is not None and kind:
            if kind == "resource" and action in AVATARS:
                p[key] = await avatar_image(db, c, s, v, target, args.get("ordinal"))
                if v.startswith("msg_"):
                    source = v
            elif kind == "message" and action == "delete_msg":
                p[key], _ = await get_ref(
                    db, s, box, v, {"own_message"}, target=target, claim=op_id
                )
            else:
                vals = v if isinstance(v, list) else [v]
                # Cache keys are scoped to readers. They never identify a group
                # file for removal, renaming, moving, transfer or link requests.
                if kind == "file" and action in {
                    "get_image",
                    "get_record",
                    "get_file",
                    "download_file_image_stream",
                    "download_file_record_stream",
                }:
                    kind = "media_file"
                resolved = [await source_value(db, s, box, item, kind, target) for item in vals]
                p[key] = resolved if isinstance(v, list) else resolved[0]
                if vals[0].startswith("msg_"):
                    source = vals[0]
        elif v is not None:
            native_type = types["fields"].get(key, types["fields"].get(key + "?"))
            if (
                type(v) is bool
                and isinstance(native_type, dict)
                and "one" in native_type
                and "boolean" not in native_type["one"]
                and "number" in native_type["one"]
            ):
                p[key] = int(v)
            elif type(v) is int and native_type == "string":
                p[key] = str(v)
            else:
                p[key] = v
    if action == "get_profile_like" and "start" in types.get("fields", {}):
        p.setdefault("start", 0)
        p.setdefault("count", 10)
    if action == "send_like" and "times" in types.get("fields", {}):
        p.setdefault("times", 1)
    # Some native schemas hide a required alternative behind several optional keys.
    alternatives = {
        "get_file": ("file", "file_id"),
        "get_image": ("file", "file_id"),
        "get_record": ("file", "file_id"),
        "get_forward_msg": ("id",),
        "download_file": ("url",),
        "delete_group_folder": ("folder", "folder_id"),
        "get_group_files_by_folder": ("folder", "folder_id"),
        "delete_custom_face": ("id", "ids", "res_id"),
        "set_group_todo": ("message_id", "message_seq"),
        "cancel_group_todo": ("message_id", "message_seq"),
        "complete_group_todo": ("message_id", "message_seq"),
        "delete_essence_msg": ("message_id",),
        "create_group_file_folder": ("name", "folder_name"),
        "set_group_member_permissions": (
            "allow_member_upload_album",
            "allow_member_temporary_session",
            "allow_member_create_group",
        ),
    }
    if (
        action.startswith("download_file")
        and action.endswith("_stream")
        and not p.keys() & {"file", "file_id"}
    ):
        raise ScopeError("choose_file")
    if action in alternatives and not p.keys() & set(alternatives[action]):
        raise ScopeError("missing_scoped_object_or_option")
    if action == "get_friend_msg_history" and (s.group or p.get("user_id") != s.target):
        raise ScopeError("history_not_this_window")
    if action == "get_group_msg_history" and (not s.group or target != s.target):
        raise ScopeError("history_not_this_window")
    if action in {"get_friend_msg_history", "get_group_msg_history"}:
        p.update(count=p.get("count", 20), disable_get_url=True)
    if action == "set_group_card" and str(p.get("user_id", "")) != s.receiver:
        await require_role(c, target, s.receiver)
    if action in {
        "mark_msg_as_read",
        "mark_group_msg_as_read",
        "mark_private_msg_as_read",
    } and not p.keys() & {"group_id", "user_id", "message_id"}:
        p["group_id" if s.group else "user_id"] = s.target
    if (action == "friend_poke" and s.group) or (action == "group_poke" and not p.get("group_id")):
        raise ScopeError("wrong_poke_surface")
    if action in {
        "get_image",
        "get_record",
        "get_file",
        "download_file_stream",
        "download_file_record_stream",
        "download_file_image_stream",
    }:
        for k in ("file", "file_id"):
            if k in p and (
                not re.fullmatch(r"[a-zA-Z0-9_+.=-]{1,512}", str(p[k])) or ".." in str(p[k])
            ):
                raise ScopeError("not_a_safe_native_file_identifier")
    if action == "add_custom_face":
        from ling.capabilities.qq_resources import stage_resource

        p["file"] = (await stage_resource(db, c, s, args["resource_ref"]))["path"]
    for k in ("name", "file_name", "new_name", "folder_name"):
        if k in p:
            validate_resource_label(str(p[k]))
    return p, target, source


async def require_role(c: Any, group: str, receiver: str, *, owner: bool = False) -> None:
    from connectors.onebot.business import invoke

    if not NUM.fullmatch(group):
        raise ScopeError("missing_group_role")
    m = await invoke(
        c, "get_group_member_info", {"group_id": group, "user_id": receiver, "no_cache": True}
    )
    if (
        not isinstance(m, dict)
        or str(m.get("group_id", "")) != group
        or str(m.get("user_id", "")) != receiver
        or m.get("role") not in ({"owner"} if owner else {"admin", "owner"})
    ):
        raise ScopeError("insufficient_verified_group_role")
