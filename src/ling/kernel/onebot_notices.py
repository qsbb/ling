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


def notice_kind(payload: Mapping[str, Any]) -> str | None:
    if payload.get("post_type") != "notice":
        return None
    kind = payload.get("notice_type")
    if kind == "notify":
        sub = payload.get("sub_type")
        return sub if sub in ("profile_like", "group_name", "title") else None
    return kind if kind in ("group_msg_emoji_like", "group_card", "group_admin") else None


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
    group = _required_id(payload.get("group_id"))
    actor = _required_id(payload.get("user_id"))
    who = "你" if actor == receiver else "一位群成员"
    if kind == "group_msg_emoji_like":
        if actor == receiver or str(payload.get("operator_id", actor)) != actor:
            raise ScopeError("invalid_reaction_sender")
        mid = _required_id(payload.get("message_id"), signed=True)
        # NapCat uses is_add. SnowLuma uses sub_type. Counts are totals, not deltas.
        add, sub = payload.get("is_add"), payload.get("sub_type")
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
            f"一位群成员在{{source}}上{action}了表情回应（编号 {'、'.join(emojis)}）。",
        )
    if kind == "group_admin":
        sub = payload.get("sub_type")
        if sub not in ("set", "unset"):
            raise ScopeError("invalid_admin_change")
        return (
            actor,
            group,
            None,
            who + ("成为了本群管理员。" if sub == "set" else "不再担任本群管理员。"),
        )
    field, change = {
        "group_card": ("card_new", f"{who}的群名片有变动。"),
        "title": ("title", f"{who}的群头衔有变动。"),
        "group_name": ("name_new", "本群的名称有变动。"),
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
    db: AsyncSession, window: Window, scope: BoundScope, mid: str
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
        return original[0].id, "本群一条群友消息"
    if own and not original:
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
        actor, target, mid, text = _event(payload, kind, receiver)
        group = kind != "profile_like"
        stamp = payload.get("time")
        now = utcnow().timestamp()
        if (
            type(stamp) is not int
            or not now - _LIFETIME < stamp <= now + 30
            or receiver != connector.configured_account_id
            or await connector.verified_recovery_receiver() != receiver
        ):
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
            if not _observable(await current_access_snapshot(db, settings=settings), actor, scope):
                raise ScopeError("notice_not_allowed")
            if (
                not group
                and await IdentityService(db).resolve_account(scope.instance, actor)
                != scope.subject
            ):
                raise ScopeError("notice_binding_unavailable")
            source: str | None
            if mid:
                source, label = await _reaction_target(db, window, scope, mid)
                text = text.format(source=label)
            else:
                source = await db.scalar(
                    select(Message.id)
                    .where(
                        Message.window_id == window.id,
                        Message.state == "completed",
                        Message.role == "user",
                        Message.retracted_at.is_(None),
                        Message.memory_hidden_at.is_(None),
                        Message.recovery_record_only.is_(False),
                    )
                    .order_by(Message.sequence.desc())
                    .limit(1)
                )
                if not source:
                    raise ScopeError("notice_history_unavailable")
            await remember(
                db,
                scope,
                connector._qq_ref_box,
                kind=_KIND,
                source_message=source,
                value={"actor": actor, "stamp": stamp, "text": text, "mid": mid},
                event_key=json.dumps([window.id, kind, target, actor, stamp, mid, text]),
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
    rows = (
        await db.scalars(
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
            .order_by(ref.expires.desc())
            .limit(16)
            .with_for_update(of=ref, skip_locked=True)
        )
    ).all()
    if not rows:
        return "", []
    if (
        not scope.group
        and await IdentityService(db).resolve_account(scope.instance, scope.target) != subject
    ):
        return "", []
    access = await current_access_snapshot(db, settings=get_settings())
    header = "QQ 平台通知（按时间排列）"
    lines: list[str] = []
    included: list[QQBoundReference] = []
    remaining = max_chars - len(header)
    for row in rows:
        try:
            data, _ = await get_ref(db, scope, box, row.id, {_KIND}, target=scope.target)
            if not _observable(access, data["actor"], scope):
                continue
            if data["mid"]:
                source, _ = await _reaction_target(db, window, scope, data["mid"])
                if source != row.source_message:
                    continue
            stamp = datetime.fromtimestamp(data["stamp"], tz=now.tzinfo)
            line = f"{stamp:%m-%d %H:%M:%S} {data['text']}"
            if len(line) + 1 > remaining:
                continue
            lines.append(line)
            included.append(row)
            remaining -= len(line) + 1
        except ScopeError:
            continue
    return ("\n".join([header, *reversed(lines)]) if lines else ""), included
