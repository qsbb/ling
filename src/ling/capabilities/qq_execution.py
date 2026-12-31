"""Account-bound OneBot execution with per-action contracts and effect-specific evidence."""

from __future__ import annotations

from contextlib import suppress
from typing import Any

from connectors.onebot.business import invoke

from ling.capabilities import (
    qq_contacts,
    qq_expressions,
    qq_flash,
    qq_qzone,
    qq_qzone_observation,
    qq_sharing,
    qq_snowluma,
)
from ling.capabilities import qq_snowluma_albums as sl_albums
from ling.capabilities import qq_snowluma_files as sl_files
from ling.capabilities import qq_snowluma_groups as sl_groups
from ling.capabilities import qq_snowluma_media as sl_media
from ling.capabilities import qq_snowluma_streams as sl_streams
from ling.capabilities.qq_catalog import (
    field_types,
    group_only,
    lock,
    observe_version,
    reaction_write_enabled,
    row_for,
    version_allowed,
    window_scope_allowed,
)
from ling.capabilities.qq_objects import parameters, require_role
from ling.capabilities.qq_observation import MID, NUM, clean, observe_data
from ling.capabilities.qq_params import GROUP_ADMIN, OWNER, REQUESTS, VERSIONS, plan_schema, valid
from ling.capabilities.qq_state import BoundScope, ScopeError, keybox, remember
from ling.domains.conversation.service import split_window_ref
from ling.infra.db import session_scope
from ling.ports.channel import ChannelError, ChannelErrorKind, emoji_like_result


def result(status: str, evidence: str, summary: str, **extra: Any) -> dict[str, Any]:
    return {"status": status, "evidence_type": evidence, "safe_summary": summary, **extra}


def scope_for(c: Any, w: Any, receiver: str, subject: str) -> BoundScope:
    parts = split_window_ref(w.connector_window_ref or "")
    if (
        not NUM.fullmatch(receiver)
        or not subject
        or w.channel != "onebot"
        or w.origin_status != "known"
        or w.origin_scope != "onebot"
        or not w.origin_instance_id
        or w.archived
        or w.contact_unavailable
        or not parts
        or parts[0] != c.instance_id
        or not NUM.fullmatch(parts[2])
        or getattr(c, "_ling_runtime_active", True) is False
        or str(c.configured_account_id) != receiver
        or w.platform_account_ref != receiver
        or not w.actor_id
        or not w.id
        or (
            (parts[1], w.visibility)
            not in {("group", "group_scope"), ("private", "subject_private")}
        )
        or (parts[1] == "private" and w.subject_id != subject)
    ):
        raise ScopeError("window_or_account_binding_changed")
    return BoundScope(
        w.actor_id,
        c.instance_id,
        receiver,
        w.id,
        subject,
        parts[2],
        parts[1] == "group",
        w.origin_instance_id,
        getattr(c, "_qq_source_port", None),
    )


def err(exc: ChannelError, write: bool) -> dict[str, Any]:
    if exc.kind == ChannelErrorKind.unauthorized:
        return result("denied", "platform_permission_denied", "当前账号或接口拒绝授权。")
    if exc.kind == ChannelErrorKind.unsupported:
        return result("unsupported", "platform_unsupported", "绑定的平台没有此接口。")
    if write and exc.kind in {ChannelErrorKind.unreachable, ChannelErrorKind.uncertain}:
        return result("unknown", "native_result_unknown", "未取得可信的最终结果，不自动重发。")
    return result("failed", "platform_rejected_or_unavailable", "平台拒绝操作或未能读取结果。")


async def _same_account(connector: Any, receiver: str) -> bool:
    # A retired runtime can still finish its final in-flight account probe.
    if not getattr(connector, "_ling_runtime_active", True):
        return False
    current = await connector.verified_recovery_receiver(refresh=True)
    return current == receiver and bool(getattr(connector, "_ling_runtime_active", True))


async def verify_effect(
    c: Any, s: BoundScope, action: str, p: dict[str, Any], target: str, *, sl: bool
) -> bool:
    """Use independent object/target-bound readback when the platform exposes it."""
    if action in {"set_custom_face_desc", "modify_custom_face"}:
        # SL synthesizes an empty desc for an omitted record. It cannot prove removal.
        if not p["desc"] or not await _same_account(c, s.receiver):
            return False
        # Both native detail methods default to the most recent 48 favorites.
        items = await invoke(c, "fetch_custom_face_detail", {"count": 48})
        return qq_expressions.description_matches(items, p, sl=sl)
    if sl and action == qq_flash.RENAME:
        return await qq_flash.renamed(c, p)
    if sl and action == "set_friends_category":
        categories = await invoke(c, "get_friends_with_category", {})
        if not qq_snowluma.validate_result("get_friends_with_category", {}, categories):
            return False
        found = [
            x.get("categoryId")
            for x in categories
            for friend in x["buddyList"]
            if str(friend["user_id"]) == p["uin"]
        ]
        return len(found) == 1 and type(found[0]) is int and found[0] == p["categoryId"]
    if sl and action == "delete_friend" and p.get("block"):
        return False  # disappearance from the friends list cannot prove a block
    if sl and action in sl_groups.CONTRACTS:
        if not await _same_account(c, s.receiver):
            return False
        if await sl_groups.readback(c, action, p):
            return True
    if action in {"set_qq_profile", "set_self_longnick", "set_qzone_profile"}:
        if not await _same_account(c, s.receiver):
            return False
        if action == "set_qzone_profile":
            d = await invoke(c, "get_qzone_profile", {})
            profile_fields = p
        else:
            lookup = (
                {"user_id": int(s.receiver)} if sl else {"user_id": s.receiver, "no_cache": True}
            )
            d = await invoke(c, "get_stranger_info", lookup)
            if (
                not isinstance(d, dict)
                or str(d.get("user_id")) != s.receiver
                or not d.get("nickname")
            ):
                return False
            profile_fields = {
                "long_nick" if k in {"longNick", "personal_note"} else k: v for k, v in p.items()
            }
            if "sex" in p:
                # Some private values also appear as unknown. That cannot prove a change to 0.
                if not p["sex"]:
                    return False
                profile_fields["sex"] = {1: "male", 2: "female"}.get(p["sex"])
        return (
            isinstance(d, dict)
            and bool(profile_fields)
            and all(d.get(k) == v for k, v in profile_fields.items())
        )
    if action in {"set_group_name", "set_group_remark", "set_group_whole_ban"}:
        d = await invoke(
            c,
            "get_group_info",
            {"group_id": int(target), "no_cache": True} if sl else {"group_id": target},
        )
        k = {
            "set_group_name": "group_name",
            "set_group_remark": "group_remark",
            "set_group_whole_ban": "group_all_shut",
        }[action]
        expected = p.get(
            {
                "set_group_name": "group_name",
                "set_group_remark": "remark",
                "set_group_whole_ban": "enable",
            }[action]
        )
        if sl and action == "set_group_whole_ban":
            if not isinstance(d, dict) or type(d.get(k)) is not int:
                return False
            expected = -1 if p["enable"] else 0
        return (
            isinstance(d, dict)
            and str(d.get("group_id")) == target
            and expected is not None
            and d.get(k) == expected
        )
    if action in {"set_group_card", "set_group_admin", "set_group_special_title"}:
        person = p["user_id"]
        d = await invoke(
            c, "get_group_member_info", {"group_id": target, "user_id": person, "no_cache": True}
        )
        k = {
            "set_group_card": "card",
            "set_group_admin": "role",
            "set_group_special_title": "title",
        }[action]
        v = {
            "card": p.get("card"),
            "role": "admin" if p.get("enable") else "member",
            "title": p.get("special_title"),
        }[k]
        return (
            isinstance(d, dict)
            and str(d.get("group_id")) == target
            and str(d.get("user_id")) == person
            and v is not None
            and d.get(k) == v
        )
    if action == "set_group_ban":
        import time

        d = await invoke(
            c,
            "get_group_member_info",
            {"group_id": target, "user_id": p["user_id"], "no_cache": True},
        )
        if (
            not isinstance(d, dict)
            or str(d.get("group_id")) != target
            or str(d.get("user_id")) != p["user_id"]
        ):
            return False
        until = d.get("shut_up_timestamp")
        if type(until) is not int:
            return False
        return (
            abs((time.time() + p["duration"]) - until) <= 60
            if p["duration"] > 0
            else until <= time.time()
        )
    if action in {"set_group_kick", "set_group_kick_members"}:
        d = await invoke(c, "get_group_member_list", {"group_id": target, "no_cache": True})
        if (
            not isinstance(d, list)
            or not d
            or not all(
                isinstance(m, dict)
                and str(m.get("group_id")) == target
                and NUM.fullmatch(str(m.get("user_id", "")))
                for m in d
            )
        ):
            return False
        seen = {str(m["user_id"]) for m in d}
        wanted = p["user_id"] if isinstance(p["user_id"], list) else [p["user_id"]]
        return s.receiver in seen and all(person not in seen for person in wanted)
    if action in {"set_essence_msg", "delete_essence_msg"} and "message_id" in p:
        d = await invoke(c, "get_essence_msg_list", {"group_id": target})
        if not isinstance(d, list) or not all(
            isinstance(m, dict) and MID.fullmatch(str(m.get("message_id", ""))) for m in d
        ):
            return False
        present = any(str(m["message_id"]) == str(p["message_id"]) for m in d)
        return present == (action == "set_essence_msg")
    if action == "_del_group_notice":
        d = await invoke(c, "_get_group_notice", {"group_id": target})
        if not isinstance(d, list) or not all(
            isinstance(m, dict) and m.get("notice_id") for m in d
        ):
            return False
        return not any(str(m["notice_id"]) == str(p["notice_id"]) for m in d)
    if action in {"set_friend_remark", "delete_friend", "set_group_leave"}:
        group = action == "set_group_leave"
        items = await invoke(
            c,
            "get_group_list" if group else "get_friend_list",
            {} if sl and not group else {"no_cache": True},
        )
        key = "group_id" if group else "user_id"
        if not isinstance(items, list) or not all(
            isinstance(d, dict) and NUM.fullmatch(str(d.get(key, ""))) for d in items
        ):
            return False
        wanted_one = str(p.get("group_id") or p.get("user_id") or p.get("friend_id"))
        matches = [d for d in items if str(d[key]) == wanted_one]
        # Absence from our list verifies *leaving*, never dissolution visible to every member.
        return (
            not matches and not p.get("is_dismiss")
            if action != "set_friend_remark"
            else len(matches) == 1 and matches[0].get("remark") == p["remark"]
        )
    return False


async def execute_onebot(
    *,
    connector: Any,
    window: Any,
    receiver: str,
    capability: str,
    args: dict[str, Any],
    operation_id: str,
    subject_id: str,
) -> dict[str, Any]:
    row = row_for(capability)
    if not row or not operation_id or not window_scope_allowed(row, window):
        return result("denied", "not_eligible", "没有这个可授权的操作或不适用于当前会话。")
    action = row["action"]
    try:
        s = scope_for(connector, window, receiver, subject_id)
        if not await _same_account(connector, receiver):
            raise ScopeError("live_account_mismatch")
        if row["route"] == "current_objects":
            if args or s.read_port is None:
                raise ScopeError("no_bound_source_reader")
            async with session_scope() as db:
                return result(
                    "observed",
                    "bound_local_source_map",
                    "当前可定位的原消息与有回执的本人消息；不标读。",
                    data=await s.read_port.current(db, s),
                )
        if row["route"] == "native_publisher":
            from ling.capabilities.qq_resources import published_directory_items

            if args:
                raise ScopeError("invalid_arguments")
            async with session_scope() as db:
                return result(
                    "observed",
                    "bound_native_publications",
                    "仅列出当前有原生签发、内容读回且与受众绑定的目录。",
                    data=await published_directory_items(db, connector, s),
                )
        if row["route"] == "client":
            from connectors.desktop.qq_actions import execute_client_action

            return await execute_client_action(
                row["capability_id"],
                args,
                connector=connector,
                window=window,
                receiver=receiver,
                subject_id=subject_id,
                operation_id=operation_id,
            )
        if capability == "qq_membership_apply":
            from connectors.desktop.qq_actions import apply_to_group

            if not valid(plan_schema("", {}, capability), args):
                raise ScopeError("invalid_apply_arguments")
            # A complete membership list is a lawful identity check, not a public search.
            member = await invoke(connector, "get_group_list", {"no_cache": True})
            if not isinstance(member, list) or any(
                not isinstance(x, dict) or not NUM.fullmatch(str(x.get("group_id", "")))
                for x in member
            ):
                return result(
                    "unknown", "membership_unavailable", "尚无可信群成员身份信息，未发起申请。"
                )
            if not await _same_account(connector, receiver):
                raise ScopeError("membership_account_rotated")
            if any(str(x["group_id"]) == args["group_number"] for x in member):
                return result(
                    "observed", "existing_membership", "已核实本账号已经在该群；没有重复申请。"
                )
            return await apply_to_group(
                connector=connector,
                window=window,
                receiver=receiver,
                subject_id=subject_id,
                group_number=args["group_number"],
                verification_answer=args.get("verification_answer"),
                operation_id=operation_id,
            )
        version = await observe_version(
            connector, refresh=True, stable_instance=window.origin_instance_id
        )
        if not version_allowed(row, version, window):
            if not s.group and group_only(action, version):
                return result("unsupported", "group_only", "当前操作只适用于群聊。")
            return result("unsupported", "unverified_version", "当前绑定版本没有已核实的接口合同。")
        sl = version == qq_snowluma.VERSION
        zone = action in qq_qzone.ACTIONS
        types = field_types(action, version if version in row["versions"] else None)
        if not valid(plan_schema(action, types, capability), args):
            raise ScopeError("invalid_typed_arguments")
        if action == "delete_msg" and str(args.get("message_ref", "")).startswith("msg_"):
            from ling.domains.conversation.recall import (
                RecallRejected,
                perform_recall,
                resolve_recall_target,
            )

            try:
                async with session_scope() as db:
                    recall = await resolve_recall_target(
                        db, window_id=s.window_id, message_id=args["message_ref"]
                    )
                    if recall.window_ref != window.connector_window_ref:
                        raise ScopeError("wrong_original_delivery_window")
                    if not await _same_account(connector, receiver):
                        raise ScopeError("binding_changed_before_dispatch")
                    outcome = await perform_recall(db, connector=connector, target=recall)
                    if not await _same_account(connector, receiver):
                        # Keep a receipt from a different account out of the original history.
                        await db.rollback()
                        return result(
                            "unknown",
                            "write_account_rotated",
                            "撤回期间账号或连接已变，无法确认结果。",
                        )
            except RecallRejected:
                raise ScopeError("own_message_receipt_missing_or_expired") from None
            return (
                result("succeeded", "native_recall_receipt", "平台确认原消息已撤回。")
                if outcome.succeeded
                else result("unknown", "recall_not_confirmed", "未核实原消息撤回，不自动重发。")
            )
        async with session_scope() as db:
            if zone:
                p = await qq_qzone.parameters(db, connector, s, action, args, sl=sl)
                target, source = s.target, None
            else:
                p, target, source = await parameters(
                    db, connector, s, action, capability, args, types, operation_id
                )
            from ling.capabilities.qq_params import native_schema

            if sl and action == sl_streams.UPLOAD:
                # parameters() has already sent and verified both acknowledgements.
                return result(
                    "succeeded",
                    "content_hash_readback",
                    "上传回执的文件大小和摘要与原件一致，可用文件引用再次读取。",
                    evidence_ref=p["sha256"],
                    data={
                        "file_ref": p["file_ref"],
                        "file_size": p["file_size"],
                        "content_sha256": p["sha256"],
                    },
                )
            if action != "upload_file_stream" and not valid(native_schema(types), p):
                raise ScopeError("native_signature_mismatch")
            wire_params = qq_snowluma.prepare(action, p) if sl and not zone else p
            if action in GROUP_ADMIN or capability == "qq_membership_dissolve":
                await require_role(
                    connector,
                    target,
                    receiver,
                    owner=action in OWNER or capability == "qq_membership_dissolve",
                )
        if action == "upload_file_stream":
            return result(
                "succeeded",
                "content_hash_readback",
                "同一接口端暂存内容的哈希匹配。",
                evidence_ref=p["sha256"],
            )
        if not await _same_account(connector, receiver):
            raise ScopeError("binding_changed_before_dispatch")
        if action == "set_msg_emoji_like" and not reaction_write_enabled(connector, window):
            return result("denied", "emoji_like_disabled", "当前账号未开放群消息贴表情。")
    except ScopeError as ex:
        return result("denied", str(ex), "来源、账号、权限或对象未通过核验，未执行目标动作。")
    except ChannelError as ex:
        return err(ex, action == sl_streams.UPLOAD)
    try:
        data = await invoke(connector, action, wire_params)
    except ChannelError as ex:
        return err(ex, row["effect"] != "read_only")
    if isinstance(data, dict) and (
        (type(data.get("result")) is int and data["result"] != 0) or data.get("ok") is False
    ):
        return result("failed", "negative_native_receipt", "平台明确返回失败。")
    if action == "set_msg_emoji_like" and not sl:
        reaction = emoji_like_result(data)
        if reaction == "rejected":
            return result("failed", "negative_native_receipt", "平台拒绝了消息表态。")
        if reaction == "uncertain":
            return result("unknown", "native_result_unknown", "消息表态结果未确认，不自动重发。")
        return result(
            "submitted", "native_action_accepted", "平台已受理消息表态，尚未核实是否生效。"
        )
    if action == "get_qzone_share_ark":
        if not await _same_account(connector, receiver):
            return result("unknown", "write_account_rotated", "账号已变动，未提供分享卡片。")
        async with session_scope() as db:
            card = await qq_qzone_observation.share_card(db, s, keybox(connector), p["feed"], data)
        if not card:
            return result("unknown", "invalid_share_card", "卡片或分享提示不完整，无法继续发送。")
        return result(
            "succeeded", "qzone_share_card", "已生成空间分享卡片。发送前须确认可见范围。", data=card
        )
    if (sl and not zone and not qq_snowluma.validate_result(action, p, data)) or (
        zone
        and row["effect"] != "read_only"
        and not qq_qzone_observation.valid_write(action, p, data)
    ):
        return result("unknown", "malformed_native_receipt", "接口回包与本次操作不符，结果未核实。")
    if sl and action == sl_albums.COMMENT:
        if str(data["user"]["uin"]) != receiver or not await _same_account(connector, receiver):
            return result(
                "unknown", "album_comment_author_mismatch", "未能核实相册评论的发送账号。"
            )
        return result("succeeded", "native_album_comment", "平台已返回本账号的同内容评论。")
    if action == "delete_msg":
        # Only a claimed own_message reference can reach this branch. invoke()
        # already checked the OneBot status and retcode, including null data.
        if not await _same_account(connector, receiver):
            return result(
                "unknown", "write_account_rotated", "撤回期间账号或连接已变，无法确认结果。"
            )
        return result("succeeded", "native_recall_receipt", "平台确认撤回了这条消息。")
    if row["effect"] == "read_only":
        # Discard data on rotation even if the old account was still valid immediately
        # before the request. A malformed/surprising identity cannot mint model handles.
        if not await _same_account(connector, receiver):
            return result("denied", "read_account_rotated", "读取期间账号已改变，没有返回内容。")
        if isinstance(data, dict):
            for key in ["group_id", "user_id"]:
                if key in p and key in data and str(p[key]) != str(data[key]):
                    return result(
                        "unknown", "native_object_mismatch", "平台返回了不同对象；未展示内容。"
                    )
        if not sl:
            applicable = version if version in VERSIONS else VERSIONS[-1]
            shape = lock()["returns"][lock()["actions"][action]["versions"][applicable][1]][0]
            if data is None or (
                shape in {"object", "array", "string"}
                and not isinstance(data, {"object": dict, "array": list, "string": str}[shape])
            ):
                return result("unknown", "malformed_read_receipt", "没有取得可核验的读取结果。")
        if not sl and action == "get_profile_like" and p.get("user_id") not in (None, receiver):
            # NapCat can silently substitute the bot's UID for an unresolved contact.
            # Only expose counts after checking the requested QQ number and native UID together.
            uid = data.get("uid") if isinstance(data, dict) else None
            profile = None
            if isinstance(uid, str) and uid.strip():
                with suppress(ChannelError):
                    profile = await invoke(
                        connector, "get_stranger_info", {"user_id": p["user_id"], "no_cache": True}
                    )
                if not await _same_account(connector, receiver):
                    return result("denied", "read_account_rotated", "核对点赞资料时账号已变化。")
            if (
                not isinstance(profile, dict)
                or str(profile.get("user_id")) != p["user_id"]
                or profile.get("uid") != uid
            ):
                return result(
                    "unknown", "like_owner_unverified", "无法确认赞数属于指定联系人，未展示统计。"
                )
        if action == "get_online_clients" and data == []:
            # NapCat can return a constant empty list after triggering a separate device probe.
            return result("unknown", "no_client_list_evidence", "未取得可核实的在线设备列表。")
        if action in {"get_group_ignore_add_request", "get_group_ignored_notifies"}:
            # These APIs return account-wide notifications without a group parameter.
            # Only project rows from groups where this bound account can currently review applicants.
            async def eligible(rows):
                allowed = []
                for entry in rows[:30] if isinstance(rows, list) else []:
                    if isinstance(entry, dict) and NUM.fullmatch(str(entry.get("group_id", ""))):
                        try:
                            await require_role(connector, str(entry["group_id"]), receiver)
                        except (ScopeError, ChannelError):
                            continue
                        allowed.append(entry)
                return allowed

            if isinstance(data, list):
                data = await eligible(data)
            elif isinstance(data, dict):
                data = {
                    k: await eligible(v)
                    for k, v in data.items()
                    if k in {"join_requests", "invited_requests", "InvitedRequest"}
                }
        async with session_scope() as db:
            observed: Any
            if capability == qq_contacts.LIKERS:
                observed = await qq_contacts.likers(db, s, keybox(connector), data)
            elif action == "get_forward_msg":
                expected = None
                try:
                    if sl and args["forward_ref"].startswith("qr_"):
                        native, expected = await qq_sharing.forward_id(
                            db, s, keybox(connector), args["forward_ref"]
                        )
                        if native != p["id"]:
                            raise ScopeError("forward_changed")
                    elif source:
                        from ling.capabilities.qq_objects import witnessed

                        await witnessed(db, s, source)
                    observed = qq_sharing.forward_contents(data, expected)
                except ScopeError:
                    observed = None
            elif action in qq_flash.READS:
                observed = await qq_flash.observe(
                    db, s, keybox(connector), action, args, p, data, sl=sl, source=source
                )
            elif sl and action in sl_streams.READS:
                observed = await sl_streams.observe(db, s, keybox(connector), action, args, p, data)
            elif action == sl_media.VOICE_LIST or (sl and action in sl_media.READS):
                observed = await sl_media.observe(
                    db, s, keybox(connector), action, args, p, data, sl=sl
                )
            elif sl and action in sl_albums.READS:
                observed = await sl_albums.observe(db, s, keybox(connector), action, args, p, data)
            elif sl and action in sl_files.READS:
                observed = await sl_files.observe(db, s, keybox(connector), action, args, p, data)
            elif sl and action in qq_contacts.READS:
                observed = await qq_contacts.observe(db, s, keybox(connector), action, data)
            elif sl and action in sl_groups.READS:
                observed = await sl_groups.observed_group(s, db, action, data)
            elif sl and action in qq_expressions.READS:
                observed = await qq_expressions.observe(
                    db, s, keybox(connector), action, args, p, data, source
                )
            elif zone:
                observed = await qq_qzone_observation.observe(
                    db, s, keybox(connector), action, data, args, p, sl=sl
                )
            else:
                observed = await observe_data(
                    db, s, keybox(connector), action, data, target=target, source=source
                )
        if observed is None or (observed == {} and data):
            return result(
                "unknown",
                "uninterpreted_native_result",
                "平台返回了数据，但没有取得可公开的已验证内容。",
            )
        return result(
            "observed",
            "bound_native_observation",
            "已读取当前授权范围的结果；不会因此标记聊天已读。",
            data=observed,
        )
    if action == sl_media.GENERATE:
        # Both vendors use the same group publication primitive for get_ai_record
        # and send_group_ai_record. An audio URL is not evidence of a silent preview.
        if not await _same_account(connector, receiver):
            return result(
                "unknown", "write_account_rotated", "群朗读期间账号已变化，无法核对结果。"
            )
        async with session_scope() as db:
            audio = await sl_media.observe(db, s, keybox(connector), action, args, p, data, sl=sl)
        if not audio:
            return result(
                "unknown",
                "group_voice_unverified",
                "未取得可核实的音频，仍可能已发到群里。请勿补发。",
            )
        return result(
            "submitted",
            "group_voice_resource",
            "已取得朗读音频，可能已发到群里。没有可核验或撤回的消息号，请勿补发。",
            data=audio,
        )
    if (
        not sl
        and action == sl_media.SEND
        and isinstance(data, dict)
        and type(data.get("message_id")) is int
        and data["message_id"] == 0
    ):
        return result(
            "submitted",
            "group_voice_no_receipt",
            "平台已受理群朗读，返回占位号，无法核对或撤回，请勿补发。",
        )
    if sl and action == sl_streams.DOWNLOAD:
        if not await _same_account(connector, receiver):
            return result("unknown", "write_account_rotated", "下载期间账号已改变，无法核实结果。")
        return result(
            "submitted",
            "connector_saved_resource",
            "平台报告已保存到下载目录，未独立核实文件内容。",
            data={"file_name": p["name"]},
        )
    if sl and action in {qq_sharing.CARD, qq_sharing.UPLOAD}:
        if not await _same_account(connector, receiver):
            return result("unknown", "write_account_rotated", "账号已变化，无法核对本次操作。")
        if action == qq_sharing.CARD:
            return result(
                "submitted", "link_card_accepted", "平台受理了图文分享，没有可核验或撤回的消息号。"
            )
        try:
            async with session_scope() as db:
                handle = await qq_sharing.uploaded(db, s, keybox(connector), args, p, data)
        except ScopeError:
            return result(
                "unknown", "forward_source_changed", "资源已提交，但原消息已变化，未提供引用。"
            )
        return result(
            "succeeded",
            "uploaded_forward_resource",
            "已取得合并转发资源，可查看内容。没有向会话发送消息。",
            data={"forward_ref": handle},
        )
    if action == qq_flash.CREATE or (sl and action == qq_flash.DOWNLOAD):
        if not await _same_account(connector, receiver):
            return result("unknown", "write_account_rotated", "账号已变化，无法确认文件集。")
        async with session_scope() as db:
            info = await qq_flash.observe(
                db, s, keybox(connector), action, args, p, data, sl=sl, source=source
            )
        if not info:
            if (
                not sl
                and action == qq_flash.CREATE
                and isinstance(data, dict)
                and isinstance(data.get("task_id"), str)
                and data["task_id"].strip()
            ):
                return result(
                    "submitted", "flash_task_only", "平台返回上传任务号，尚无可引用的文件集。"
                )
            return result("unknown", "unconfirmed_file", "未核实对应的闪传文件或文件集。")
        if action == qq_flash.CREATE:
            return result(
                "submitted", "flash_task_created", "平台已分配文件集，尚未证实上传完毕。", data=info
            )
        import hashlib

        try:
            body, _ = await connector.fetch_media(data["url"])
        except ChannelError as ex:
            return err(ex, False)
        if (
            not isinstance(body, bytes)
            or len(body) != info["file_size"]
            or not await _same_account(connector, receiver)
        ):
            return result("unknown", "flash_bytes_unverified", "未能从原账号核对完整文件内容。")
        info["content_sha256"] = hashlib.sha256(body).hexdigest()
        return result(
            "succeeded", "flash_bytes_verified", "已读取与声明大小匹配的文件内容。", data=info
        )
    if not sl and action == qq_flash.DOWNLOAD:
        if not isinstance(data, dict) or type(data.get("result")) is not int:
            return result("unknown", "unconfirmed_flash_download", "尚未核实闪传下载任务。")
        return result(
            "submitted", "flash_download_started", "平台已受理整套文件的下载，尚未核实完成。"
        )
    if action == qq_flash.SEND:
        if not sl:
            if not isinstance(data, dict) or type(data.get("errCode")) is not int:
                return result("unknown", "unconfirmed_flash_send", "没有可信的闪传发送回执。")
            if data["errCode"] != 0:
                return result("failed", "negative_native_receipt", "平台拒绝了闪传分享。")
        if not await _same_account(connector, receiver):
            return result(
                "unknown", "write_account_rotated", "闪传期间账号改变，无法核准发送结果。"
            )
        return result(
            "submitted", "flash_share_accepted", "平台已受理闪传分享，没有可供核对或撤回的消息号。"
        )
    if action == "send_qzone_msg":
        if not await _same_account(connector, receiver):
            return result("unknown", "write_account_rotated", "账号已变动，无法核准新动态。")
        async with session_scope() as db:
            ref = await remember(
                db,
                s,
                keybox(connector),
                kind="sl_zone_post" if sl else "post",
                value={"value": data["tid"], "label": clean(p["content"])[:160]},
            )
        return result(
            "submitted",
            "native_object_receipt",
            "QQ 返回了新说说的标识，可见范围尚未独立核实。",
            data={"tid_ref": ref},
        )
    if action == "upload_images_to_qun_album":
        # The native aggregate response has no trustworthy mapping from input array positions to
        # uploaded items. Do not silently claim all files (or retry all of a partial upload).
        items = [{"resource_ref": ref, "status": "unknown"} for ref in args.get("files_refs", [])]
        return result(
            "submitted",
            "native_album_batch_accepted",
            "批次已提交。平台未逐张回执；不把未证实的文件标成功，也不重传整批。",
            data={"items": items},
        )
    if capability in REQUESTS:
        return result(
            "submitted",
            "native_request_decision_accepted",
            "已提交该请求的处理结果；这不证明对方已入群或已加好友。",
        )
    if action in {
        "send_msg",
        "send_forward_msg",
        "forward_group_single_msg",
        "forward_friend_single_msg",
        "send_group_ai_record",
        "send_custom_face",
    }:
        if not isinstance(data, dict) or not MID.fullmatch(str(data.get("message_id", ""))):
            return result(
                "unknown", "no_native_message_id", "平台未提供目标消息号，不宣称送达，也不重发。"
            )
        if not await _same_account(connector, receiver):
            return result(
                "unknown",
                "write_account_rotated",
                "发送期间账号或连接已变化，无法核准消息号，不重复发送。",
            )
        verified_nodes = True
        if action == "send_forward_msg":
            fwd = data.get("forward_id") or data.get("res_id")
            wanted = [x["data"]["id"] for x in p["message"]]
            back = None
            if isinstance(fwd, str) and 0 < len(fwd) <= 512:
                with suppress(ChannelError):
                    back = await invoke(connector, "get_forward_msg", {"id": fwd})
            nodes = back.get("messages") if isinstance(back, dict) else None
            if not await _same_account(connector, receiver):
                return result(
                    "unknown", "write_account_rotated", "核对转发内容时账号已改变，不重复发送。"
                )
            verified_nodes = (
                isinstance(nodes, list)
                and [str(x.get("message_id", "")) if isinstance(x, dict) else "" for x in nodes]
                == wanted
            )
        async with session_scope() as db:
            ref = await remember(
                db,
                s,
                keybox(connector),
                kind="own_message",
                target=target,
                value=str(data["message_id"]),
                event_key=operation_id,
                ttl=86400,
            )
        if not verified_nodes:
            return result(
                "submitted",
                "native_forward_card_unverified_items",
                "已收到合并卡片的消息号，但未逐条核实原内容。不重发。",
                evidence_ref=ref,
                data={
                    "own_message_ref": ref,
                    "submitted_items": len(p["message"]),
                    "verified_items": 0,
                },
            )
        return result(
            "succeeded",
            "native_message_id",
            "平台返回目标消息号。",
            evidence_ref=ref,
            data={"own_message_ref": ref},
        )
    try:
        if sl and action in sl_files.CONTRACTS:
            if not await _same_account(connector, receiver):
                return result(
                    "unknown", "write_account_rotated", "文件操作期间账号改变，无法确认结果。"
                )
            found = await sl_files.readback(connector, action, p, data)
            if found and await _same_account(connector, receiver):
                return result(
                    "succeeded", "native_state_readback", "已在目标群目录核实文件或文件夹。"
                )
            return result(
                "submitted",
                "native_action_accepted",
                "平台已接受文件操作，尚无最终状态的独立回读。",
            )
        if await verify_effect(connector, s, action, p, target, sl=sl):
            if not await _same_account(connector, receiver):
                return result(
                    "unknown",
                    "write_account_rotated",
                    "核对状态时账号或连接已变化，无法确认操作结果。",
                )
            return result("succeeded", "native_state_readback", "已从原账号读回目标状态。")
    except ChannelError:
        return result(
            "unknown", "readback_unavailable", "已派发，但原账号无法核实最终变化，不重复执行。"
        )
    if (
        not zone
        and isinstance(data, dict)
        and any(k in data for k in {"file_id", "fileset_id", "task_id"})
    ):
        if not await _same_account(connector, receiver):
            return result("unknown", "write_account_rotated", "账号已改变，无法确认返回的对象。")
        async with session_scope() as db:
            info = await observe_data(
                db, s, keybox(connector), action, data, target=target, source=source
            )
        return result(
            "submitted",
            "native_object_receipt",
            "平台提供了已提交对象标识，未宣称接收方已经看到。",
            data=info,
        )
    return result(
        "submitted", "native_action_accepted", "绑定接口接受了本次操作；尚无最终状态的独立回读。"
    )
