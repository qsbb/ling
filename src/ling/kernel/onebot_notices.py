"""Passive QQ observations. Only an existing conversation can receive an observation.

The short-lived object is attached to an existing message so that clearing the
window also removes its visibility. It never enters the user-message pipeline.
"""

from __future__ import annotations

import json
from collections.abc import Mapping
from datetime import datetime
from typing import Any

from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from ling.capabilities.qq_state import BoundScope, QQBoundReference, ScopeError, get_ref, remember
from ling.domains.identity.service import IdentityService
from ling.infra.db import session_scope
from ling.infra.models import Message, Window, utcnow
from ling.infra.platform_messages import ONEBOT_ANONYMOUS_SENDER_IDS
from ling.infra.platform_window import split_window_ref
from ling.kernel.access import check_access
from ling.settings.connector_overrides import current_access_snapshot

_KIND = "qq_notice"
# Match the existing short-lived QQ object retention ceiling, measured from the event.
_LIFETIME = 86400
_NOTICE_BATCH = 16
_PRIVATE = ("profile_like", "friend_add", "input_status", "online_file_send", "online_file_receive")


def notice_kind(payload: Mapping[str, Any]) -> str | None:
    if payload.get("post_type") != "notice":
        return None
    kind = payload.get("notice_type")
    if kind == "notify":
        sub = payload.get("sub_type")
        return (
            sub
            if sub in ("profile_like", "group_name", "title", "input_status", "gray_tip")
            else None
        )
    if kind in ("group_increase", "group_decrease"):
        # Our own membership changes must still reach the contact lifecycle,
        # including when ordinary group observation is suspended.
        if str(payload.get("user_id")) == str(payload.get("self_id")) or payload.get(
            "sub_type"
        ) in ("kick_me", "disband"):
            return None
        return kind
    return (
        kind
        if kind
        in (
            "group_msg_emoji_like",
            "group_card",
            "group_admin",
            "group_upload",
            "group_ban",
            "essence",
            "friend_add",
            "online_file_send",
            "online_file_receive",
            "bot_offline",
        )
        else None
    )


def _required_id(value: object, *, signed: bool = False) -> str:
    from ling.kernel.onebot_recovery import _stable_id

    number = _stable_id(value, signed=signed)
    if not number or not int(number) or str(int(number)) != number:
        raise ScopeError("invalid_notice_id")
    return number


def _event(payload: dict, kind: str, receiver: str) -> tuple[str, str, str | None, str]:
    """Render fixed facts, never a nickname, raw card, event text, or user instruction."""
    if kind == "profile_like":
        actor = _required_id(payload.get("operator_id"))
        times = payload.get("times")
        if (
            actor == receiver
            or "group_id" in payload
            or type(times) is not int
            or times <= 0
            or payload.get("user_id") is not None
            and str(payload["user_id"]) != actor
        ):
            raise ScopeError("invalid_profile_like")
        return actor, actor, None, f"这位联系人给你的 QQ 资料点了 {times} 个赞。"
    sub = payload.get("sub_type")
    if kind in _PRIVATE:
        online = kind in ("online_file_send", "online_file_receive")
        peer = _required_id(payload.get("peer_id" if online else "user_id"))
        if (
            peer == receiver
            or str(payload.get("group_id", 0)) != "0"
            or str(payload.get("user_id", peer)) != peer
        ):
            raise ScopeError("invalid_private_notice")
        if kind == "friend_add":
            text = "你和这位联系人已成为 QQ 好友。"
        elif kind == "input_status":
            status = payload.get("event_type")
            if type(status) is not int or status not in (1, 3):
                raise ScopeError("invalid_input_status")
            text = "对方当时正在输入。" if status == 1 else "对方当时正在录制语音。"
        elif kind == "online_file_receive" and sub == "cancel":
            text = "对方取消了向你发送在线文件。"
        elif kind == "online_file_send" and sub in ("receive", "refuse"):
            text = "对方接受了在线文件传输。" if sub == "receive" else "对方拒绝了在线文件传输。"
        else:
            raise ScopeError("invalid_online_file_status")
        return peer, peer, None, text

    group = _required_id(payload.get("group_id"))
    if kind == "group_ban" and str(payload.get("user_id")) == "0":
        # NapCat represents a whole-group mute as user_id=0, duration=-1.
        operator = _required_id(payload.get("operator_id"))
        duration = payload.get("duration")
        if type(duration) is int:
            if sub == "ban" and (duration == -1 or duration > 0):
                return operator, group, None, "本群开启了全员禁言。"
            if sub == "lift_ban" and duration == 0:
                return operator, group, None, "本群解除了全员禁言。"
        raise ScopeError("invalid_group_ban")

    actor = _required_id(payload.get("user_id"))
    who = "你" if actor == receiver else f"群成员（QQ 号 {actor}）"
    if kind == "group_increase" and actor != receiver and sub in ("approve", "invite"):
        return actor, group, None, f"有新成员加入本群（QQ 号 {actor}）。"
    if kind == "group_decrease" and actor != receiver and sub in ("leave", "kick"):
        return (
            actor,
            group,
            None,
            f"{who}退出了本群。" if sub == "leave" else f"{who}被移出了本群。",
        )
    if kind == "group_ban":
        duration = payload.get("duration")
        if type(duration) is int:
            if sub == "ban" and duration > 0:
                return actor, group, None, f"{who}被禁言了 {duration} 秒。"
            if sub == "lift_ban" and duration == 0:
                return actor, group, None, f"{who}被解除了禁言。"
        raise ScopeError("invalid_group_ban")
    if kind == "group_upload":
        file = payload.get("file")
        if (
            not isinstance(file, dict)
            or not isinstance(file.get("id"), str)
            or not file["id"].strip()
            or type(file.get("size")) is not int
            or file["size"] < 0
        ):
            raise ScopeError("invalid_group_upload")
        return actor, group, None, f"{who}上传了一个群文件（{file['size']} 字节）。"
    if kind == "gray_tip":
        # This can be user-generated content disguised as a system notice.
        _required_id(payload.get("message_id"), signed=True)
        if not isinstance(payload.get("content"), str) or not payload["content"]:
            raise ScopeError("invalid_gray_tip")
        return actor, group, None, "群里出现了一条来源未核实的灰色提示。"
    if kind == "essence":
        if sub not in ("add", "delete") or _required_id(payload.get("sender_id")) != actor:
            raise ScopeError("invalid_essence")
        mid = _required_id(payload.get("message_id"), signed=True)
        text = "{source}被设为精华。" if sub == "add" else "{source}被移出了精华。"
        return actor, group, mid, text
    if kind == "group_msg_emoji_like":
        if actor == receiver or str(payload.get("operator_id", actor)) != actor:
            raise ScopeError("invalid_reaction_sender")
        mid = _required_id(payload.get("message_id"), signed=True)
        # NapCat uses is_add. SnowLuma uses sub_type. Counts are totals, not deltas.
        add = payload.get("is_add")
        if "is_add" in payload and type(add) is not bool:
            raise ScopeError("invalid_reaction")
        if sub is not None:
            if sub not in ("add", "remove") or (add is not None and add != (sub == "add")):
                raise ScopeError("invalid_reaction")
            add = sub == "add"
        likes = payload.get("likes")
        if (
            add is None
            or not isinstance(likes, list)
            or not likes
            or not all(isinstance(like, dict) for like in likes)
        ):
            raise ScopeError("invalid_reaction")
        emojis = sorted(
            {
                "0" if str(like.get("emoji_id")) == "0" else _required_id(like.get("emoji_id"))
                for like in likes
            }
        )
        action = "添加" if add else "取消"
        return (
            actor,
            group,
            mid,
            f"{who}在{{source}}上{action}了表情回应（编号 {'、'.join(emojis)}）。",
        )
    if kind == "group_admin":
        if sub not in ("set", "unset"):
            raise ScopeError("invalid_admin_change")
        return (
            actor,
            group,
            None,
            who + ("成为了本群管理员。" if sub == "set" else "不再担任本群管理员。"),
        )
    if kind not in ("group_card", "title", "group_name"):
        raise ScopeError("invalid_group_change")
    field, change = {
        "group_card": ("card_new", f"{who}的群名片有变动。"),
        "title": ("title", f"{who}的群头衔有变动。"),
        "group_name": ("name_new", f"本群的名称有变动，修改者为{who}。"),
    }[kind]
    if not isinstance(payload.get(field), str):
        raise ScopeError("invalid_group_change")
    return actor, group, None, change


def _scope(window: Window, connector: Any) -> BoundScope:
    parts = split_window_ref(window.connector_window_ref or "")
    key = window.trusted_instance_key
    if (
        not parts
        or parts[0] != connector.instance_id
        or window.channel != "onebot"
        or not key
        or key != getattr(connector, "_ling_instance_key", key)
        or getattr(connector, "_ling_runtime_active", True) is False
        or not window.platform_account_ref
        or window.platform_account_ref != connector.configured_account_id
        or window.archived
        or window.contact_unavailable
        or window.historical_parent_id
        or window.visibility != ("group_scope" if parts[1] == "group" else "subject_private")
    ):
        raise ScopeError("notice_window_unavailable")
    return BoundScope(
        window.actor_id,
        parts[0],
        window.platform_account_ref,
        window.id,
        window.subject_id,
        parts[2],
        parts[1] == "group",
        key[1],
    )


def _observable(access: Any, actor: str, scope: BoundScope) -> bool:
    return (
        actor not in ONEBOT_ANONYMOUS_SENDER_IDS
        and check_access(
            actor,
            mode=access.mode,
            allow_list=access.allow_list,
            allow_groups=access.allow_groups,
            group_id=scope.target if scope.group else None,
        ).observable
    )


async def _reaction_target(
    db: AsyncSession, window: Window, scope: BoundScope, mid: str, sender: str | None = None
) -> tuple[str, str]:
    from ling.kernel.group_recent_speech import quoted_group_speech
    from ling.kernel.qq_native_witness import READER

    original = await READER.lookup_mid(db, scope, mid)
    latest = await db.scalar(
        select(func.max(Message.sequence)).where(Message.window_id == window.id)
    )
    own = await quoted_group_speech(
        db,
        window,
        platform_id=mid,
        anchor_sequence=(latest or 0) + 1,
        anchor_at=utcnow(),
    )
    if original and not own:
        if sender is not None:
            proof = (original.proof or "").split(":", 4)
            if len(proof) < 4 or proof[3] != sender:
                raise ScopeError("notice_author_mismatch")
        return original[0].id, "本群一条群友消息"
    if own and not original and sender in (None, scope.receiver):
        return own.message.message_id, "你发到本群的一条消息"
    raise ScopeError("reaction_target_unavailable")


async def observe_notice(
    app: Any,
    connector: Any,
    instance: tuple[str, str],
    payload: dict,
    kind: str,
) -> dict:
    try:
        receiver = _required_id(payload.get("self_id"))
        stamp = payload.get("time")
        now = utcnow().timestamp()
        if (
            type(stamp) is not int
            or not now - _LIFETIME < stamp <= now + 30
            or receiver != connector.configured_account_id
        ):
            raise ScopeError("unverified_notice")
        if kind == "bot_offline":
            # Cannot require a successful login query after the reported logout.
            # Only affect the short-lived health cache of the matching instance.
            if (
                _required_id(payload.get("user_id")) != receiver
                or getattr(connector, "_ling_instance_key", instance) != instance
                or stamp < now - connector.health_cache_seconds
            ):
                raise ScopeError("unverified_offline_notice")
            connector.observe_offline()
            return {"accepted": True, "status": "account_offline", "decision": "no_reply"}
        actor, target, mid, text = _event(payload, kind, receiver)
        group = kind not in _PRIVATE
        if await connector.verified_recovery_receiver() != receiver:
            raise ScopeError("unverified_notice")
        reference = f"{connector.instance_id}:{'group' if group else 'private'}:{target}"
        settings = app.state.settings
        async with session_scope() as db:
            matches = (
                await db.scalars(
                    select(Window)
                    .where(
                        Window.actor_id == settings.actor_id,
                        Window.channel == "onebot",
                        Window.origin_status == "known",
                        Window.origin_scope == instance[0],
                        Window.origin_instance_id == instance[1],
                        Window.platform_account_ref == receiver,
                        Window.connector_window_ref == reference,
                        Window.archived.is_(False),
                        Window.historical_parent_id.is_(None),
                    )
                    .limit(2)
                )
            ).all()
            if len(matches) != 1:
                raise ScopeError("notice_window_unavailable")
            window = matches[0]
            scope = _scope(window, connector)
            access = await current_access_snapshot(db, settings=settings)
            if not _observable(access, actor, scope):
                raise ScopeError("notice_not_allowed")
            operator = None
            if kind in ("group_ban", "essence") or (
                kind == "group_decrease" and payload.get("sub_type") == "kick"
            ):
                # A missing/hidden moderator does not invalidate the visible change.
                try:
                    candidate = _required_id(payload.get("operator_id"))
                except ScopeError:
                    pass
                else:
                    if _observable(access, candidate, scope):
                        operator = candidate
            if (
                not group
                and await IdentityService(db).resolve_account(scope.instance, actor)
                != scope.subject
            ):
                raise ScopeError("notice_binding_unavailable")
            source: str | None
            sender = actor if kind == "essence" else None
            if mid:
                source, label = await _reaction_target(db, window, scope, mid, sender)
                author = f"，作者 QQ 号 {sender}" if sender and sender != receiver else ""
                text = text.format(source=f"{label}（原消息号 {mid}{author}）")
            else:
                source = await db.scalar(
                    select(Message.id)
                    .where(
                        Message.window_id == window.id,
                        Message.state == "completed",
                        Message.role == "user",
                        Message.retracted_at.is_(None),
                        Message.recalled_at.is_(None),
                        Message.memory_hidden_at.is_(None),
                        Message.recovery_record_only.is_(False),
                    )
                    .order_by(Message.sequence.desc())
                    .limit(1)
                )
                if not source:
                    raise ScopeError("notice_history_unavailable")
            # Repeated input signals before the next message describe the same activity.
            # Distinct same-size uploads in the same second are separate events.
            event = [window.id, kind, target, actor, stamp, mid, text]
            if kind == "input_status":
                event = [window.id, kind, actor, source, text]
            elif kind == "group_upload":
                event.append(payload["file"]["id"])
            elif kind == "gray_tip":
                event.append(str(payload["message_id"]))
            await remember(
                db,
                scope,
                connector._qq_ref_box,
                kind=_KIND,
                source_message=source,
                value={
                    "actor": actor,
                    "stamp": stamp,
                    "text": text,
                    "mid": mid,
                    "sender": sender,
                    "operator": operator,
                },
                event_key=json.dumps(event),
                ttl=max(1, min(_LIFETIME, int(stamp + _LIFETIME - now))),
            )
    except ScopeError as exc:
        return {"accepted": False, "reason": str(exc)}
    return {"accepted": True, "status": "notice_observed", "decision": "no_reply"}


async def current_notices(
    db: AsyncSession,
    window: Window,
    connector: Any,
    *,
    subject: str,
    now: datetime,
    max_chars: int,
) -> tuple[str, list[QQBoundReference]]:
    """One projection in the original QQ conversation. No tool or cross-window lookup."""
    from ling.config import get_settings

    box = getattr(connector, "_qq_ref_box", None)
    if not box:
        return "", []
    try:
        scope = _scope(window, connector)
    except ScopeError:
        return "", []
    if not scope.group and scope.subject != subject:
        return "", []
    # Keep selection and inclusion in the same transaction. A concurrent turn
    # must not see these rows, and a dropped contribution must remain unread.
    ref = QQBoundReference
    rows = await db.stream_scalars(
        select(ref)
        .join(Message, Message.id == ref.source_message)
        .where(
            Message.window_id == window.id,
            Message.retracted_at.is_(None),
            Message.recalled_at.is_(None),
            Message.memory_hidden_at.is_(None),
            ref.actor == scope.actor,
            ref.instance == scope.db_instance,
            ref.receiver == scope.receiver,
            ref.kind == _KIND,
            ref.window_id == scope.window_id,
            ref.subject == scope.subject,
            ref.target == scope.target,
            ref.expires > now,
            ref.claimed_by.is_(None),
        )
        .order_by(ref.expires.desc(), ref.id.desc())
        .execution_options(yield_per=_NOTICE_BATCH)
        .with_for_update(of=ref, skip_locked=True)
    )
    access = None
    header = "QQ 平台通知（按时间排列）"
    lines: list[str] = []
    included: list[QQBoundReference] = []
    remaining = max_chars - len(header)
    try:
        # Count *visible* facts, not raw candidates. A full page of blocked or
        # withdrawn observations must not hide older visible activity until expiry.
        async for row in rows:
            if access is None:
                if (
                    not scope.group
                    and await IdentityService(db).resolve_account(scope.instance, scope.target)
                    != subject
                ):
                    return "", []
                access = await current_access_snapshot(db, settings=get_settings())
            try:
                data, _ = await get_ref(db, scope, box, row.id, {_KIND}, target=scope.target)
                if not _observable(access, data["actor"], scope):
                    continue
                if data["mid"]:
                    source, _ = await _reaction_target(
                        db, window, scope, data["mid"], data.get("sender")
                    )
                    if source != row.source_message:
                        continue
                stamp = datetime.fromtimestamp(data["stamp"], tz=now.tzinfo)
                line = f"{stamp:%m-%d %H:%M:%S} {data['text']}"
                operator = data.get("operator")
                if operator and scope.group and _observable(access, operator, scope):
                    line += (
                        " 操作者为你。"
                        if operator == scope.receiver
                        else f" 操作者 QQ 号 {operator}。"
                    )
                if len(line) + 1 > remaining:
                    continue
                lines.append(line)
                included.append(row)
                remaining -= len(line) + 1
            except ScopeError:
                continue
            if len(included) >= _NOTICE_BATCH or remaining <= 0:
                break
    finally:
        await rows.close()
    return ("\n".join([header, *reversed(lines)]) if lines else ""), included
