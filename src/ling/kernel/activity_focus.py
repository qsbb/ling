"""Project witnessed activity into the current decision and switch attention on explicit choice."""
from __future__ import annotations

import json

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from ling.capabilities.tools import ToolRisk, ToolSpec
from ling.domains.activity.service import ActivityService
from ling.domains.activity_sources import source_current
from ling.infra.db import session_scope
from ling.infra.models import ActivityRow, DesktopTaskRow, IntentRow, Message, Window, utcnow
from ling.kernel.calendar_lineage import CalendarLineage


async def _visible(session, row, window):
    if not await source_current(session, row):
        return False
    if await session.scalar(select(DesktopTaskRow.id).where(
        DesktopTaskRow.actor_id == row.actor_id, DesktopTaskRow.activity_id == row.id,
        DesktopTaskRow.state.in_(("failed", "interrupted", "cancelled")),
    ).limit(1)):
        return False
    lineage = CalendarLineage(session, row.actor_id)
    if await lineage.activity(row):
        return False
    intent = await session.get(IntentRow, row.intent_id) if row.intent_id else None
    if intent and intent.source_kind == "self":
        from ling.domains.intent.self_source import source_visibility

        if not await source_visibility(session, actor=row.actor_id, ref=intent.source_ref or "",
                                       window_id=intent.window_id, subject_id=intent.subject_id, kind="act"):
            return False
        if intent.source_ref.startswith("segment:") and await lineage.referenced([
            intent.source_ref.replace("segment:", "schedule_segment:", 1)
        ]):
            return False
    bound = bool(intent and (intent.subject_id or intent.window_id))
    if window is None:
        return not bound and row.visibility in {"actor_private", "public"}
    if row.actor_id != window.actor_id:
        return False
    if (video := row.checkpoint.get("video_session")) and row.visibility == "actor_private":
        return bool(
            (row.kind == "video_browse" or row.intent_id) and window.channel == "web"
            and window.visibility == "subject_private" and window.subject_id == video.get("subject")
        )
    if bound:
        return bool(intent.window_id == window.id and intent.subject_id == window.subject_id
                    and row.visibility in {"window_private", "subject_private", "public"}
                    and window.visibility == "subject_private")
    return row.visibility == "public"


async def current_view(session: AsyncSession, *, actor: str, window: Window | None = None):
    svc = ActivityService(session, actor_id=actor)
    current = await svc.current()
    if current:
        row = await session.get(ActivityRow, current.activity_id)
        if await _visible(session, row, window):
            return current
    return None


def conversation_surface(window: Window) -> bool:
    if window.channel == "web":
        return True
    from ling.domains.conversation.service import split_window_ref

    address = split_window_ref(window.platform_reference)
    return bool(window.trusted_instance_key and window.platform_account_ref and address and not window.historical_parent_id
                and not window.onebot_receive_only and not window.contact_unavailable
                and window.trusted_instance_key[0] == window.channel and window.channel in {"onebot", "qqbot"})


async def conversation_clues(session, *, actor: str, subject: str | None, window_id: str):
    from ling.kernel.audience import AudienceSnapshot

    window = await session.get(Window, window_id)
    if (window is None or window.actor_id != actor or window.archived or not conversation_surface(window)
            or (window.visibility != "group_scope" and window.subject_id != subject)):
        return None
    snapshot = await AudienceSnapshot.freeze(session, subject_id=window.subject_id, window_id=window_id,
                                              window_visibility=window.visibility)
    if snapshot.mode.value == "sealed":
        return None
    return await current_view(session, actor=actor, window=window)


async def own_clues(session, actor: str) -> dict:
    svc = ActivityService(session, actor_id=actor)
    current = await current_view(session, actor=actor)
    rows = await session.scalars(select(ActivityRow).where(
        ActivityRow.actor_id == actor, ActivityRow.state.in_(["running", "paused"]),
        ActivityRow.attention.is_not(None),
    ).order_by(ActivityRow.updated_at.desc(), ActivityRow.id))
    unfinished = []
    for row in rows:
        if current and row.id == current.activity_id:
            continue
        if await _visible(session, row, None):
            unfinished.append(svc._view(row).attention.render())
        if len(unfinished) == 3:
            break
    return {"眼前": current.attention.render() if current else "不确定", "手上未完": unfinished}


def conversation_focus_tool(*, actor: str, subject_id: str, window_id: str, turn_id: str, current_id: str):
    spec = ToolSpec(
        "focus_conversation", "1", "把注意力从手头的活动切到当前对话，并留下原来的恢复点。"
        "只看一眼或顺手回话也可以继续原来的事。",
        ToolRisk.reversible, False, True, model_callable=True, output_untrusted=False,
        input_schema={"type": "object", "properties": {}, "additionalProperties": False},
    )

    async def switch(args: dict) -> str:
        if args:
            raise ValueError("不需要指定会话")
        async with session_scope() as session:
            window = await session.get(Window, window_id)
            if not window or window.actor_id != actor or (window.visibility != "group_scope" and window.subject_id != subject_id) or window.archived:
                return "当前对话已变化"
            view = await conversation_clues(session, actor=actor, subject=subject_id, window_id=window_id)
            query = select(Message.id).where(
                Message.window_id == window_id, Message.turn_id == turn_id, Message.role == "user",
                Message.retracted_at.is_(None), Message.recalled_at.is_(None), Message.memory_hidden_at.is_(None),
            )
            if window.channel == "onebot":
                from ling.domains.conversation.service import split_window_ref
                from ling.kernel.qq_viewport import QQViewport

                address = split_window_ref(window.platform_reference)
                if not address or not window.platform_account_ref:
                    return "无法确认当前账号的原消息"
                screen = QQViewport(window.id, actor, address[0], window.platform_account_ref)
                msg = await screen.witnessed_turn(session, turn_id)
            else:
                if window.channel != "web":
                    from ling.infra.models import IdempotencyKey
                    from ling.infra.platform_messages import PLATFORM_MESSAGE_ID_SCOPE

                    query = query.join(IdempotencyKey, IdempotencyKey.key == Message.id).where(
                        IdempotencyKey.scope == PLATFORM_MESSAGE_ID_SCOPE, IdempotencyKey.result_ref != "",
                    )
                msg = await session.scalar(query.limit(1))
            if not msg or not view or view.activity_id != current_id:
                return "原活动已不在前台"
            switched = await ActivityService(session, actor_id=actor).switch_to_conversation(
                window_id=window_id, expected_activity_id=current_id, receipt_ref=f"{window.channel}_turn:{turn_id}", at=utcnow(),
            )
            return json.dumps({"切到本对话": switched, "打开的消息": msg if switched else None}, ensure_ascii=False)

    return spec, switch
