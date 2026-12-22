"""One real decision at a private activity boundary, followed by normal continuation."""

from __future__ import annotations

import json

from sqlalchemy import select

from ling.domains.activity.service import ActivityService
from ling.domains.desktop import local_workshop
from ling.domains.intent.service import IntentService
from ling.infra.db import session_scope
from ling.infra.models import ActivityRow, IntentRow, ScheduleSegmentRow, utcnow
from ling.kernel import (
    activity_continuity,
    activity_creative,
    activity_search,
    independent_activity,
)
from ling.kernel.work import boundaries
from ling.models.call_evidence import track_calls

from .catalog import INTENTS


async def _start(settings, run):
    now, actor = utcnow(), settings.actor_id
    async with session_scope() as db:
        if not await boundaries.attention(db, actor, now):
            return None
        if run.feature == "public_open":
            rows = await db.scalars(
                select(ActivityRow)
                .where(
                    ActivityRow.actor_id == actor,
                    ActivityRow.kind == "independent",
                    ActivityRow.visibility == "actor_private",
                    ActivityRow.state.in_(("running", "paused")),
                )
                .order_by(ActivityRow.updated_at.desc())
            )
            for row in rows:
                if not activity_continuity.ready(row, now) or not row.intent_id:
                    continue
                intent = await db.get(IntentRow, row.intent_id)
                if (await activity_search.offer(db, settings, row, intent)).get(
                    "可打开的编号及进度"
                ):
                    return row.id, row.checkpoint["step"]
            return None
        # A manual wish still needs a real, currently started and unbound private slot.
        segment = await db.scalar(
            select(ScheduleSegmentRow)
            .join(ActivityRow, ActivityRow.schedule_segment_id == ScheduleSegmentRow.id)
            .where(
                ActivityRow.actor_id == actor,
                ActivityRow.started_at.is_not(None),
                ActivityRow.ended_at.is_(None),
                ScheduleSegmentRow.start_at <= now,
                ScheduleSegmentRow.end_at > now,
                ScheduleSegmentRow.is_leaf.is_(True),
                ScheduleSegmentRow.status == "current",
            )
            .order_by(ActivityRow.started_at.desc())
            .limit(1)
        )
        if not segment or not await activity_creative.own_slot(db, actor, segment.id):
            return None
        intents = IntentService(db, actor_id=actor)
        item = await intents.propose(
            goal=INTENTS[run.feature],
            source_kind="self",
            source_ref="segment:" + segment.id,
            kind="act",
            visibility="actor_private",
            not_before=now,
            expires_at=segment.end_at,
            dedupe_key=run.id,
        )
        if not item:
            return None
        ref = await ActivityService(db, actor_id=actor).accept_intent(item, now=now, enqueue=False)
        await intents.handed_off(item.intent_id, ref)
        return ref.removeprefix("activity:"), 0


async def activity(app, settings, run):
    if run.feature in {"open_work", "save_work"}:
        desk = local_workshop
        if not desk.available(settings.data_dir, settings.actor_id):
            return run.block("当前角色尚未配置专属作品区")
        if run.feature == "save_work" and not desk.writable(settings.data_dir, settings.actor_id):
            return run.block("当前作品区不可写")
        if run.feature == "open_work" and not desk.inventory(settings.data_dir, settings.actor_id):
            return run.block("当前作品区还没有可读的旧作")
    boundary = await _start(settings, run)
    if not boundary:
        return run.block(
            "当前没有可继续阅读的检索结果"
            if run.feature == "public_open"
            else "当前没有可用的独处时段，或角色正在休息、对话"
        )
    aid, revision = boundary
    run.steps.append("已核对活动来源与当前时段")
    selected = independent_activity.SelectedStep(run.feature, INTENTS[run.feature])
    try:
        async with track_calls("activity", aid, attempt=revision):
            await independent_activity.step(
                settings,
                app.state.router,
                activity_id=aid,
                revision=revision,
                clock=utcnow,
                selected=selected,
            )
    finally:
        run.called = selected.offered
        if run.feature != "public_open" and not selected.observation:
            async with session_scope() as db:
                row = await db.get(ActivityRow, aid, with_for_update=True)
                if row and row.state == "proposed" and row.checkpoint.get("step") == 0:
                    await ActivityService(db, actor_id=settings.actor_id).transition(
                        row.id,
                        "cancelled",
                        now=utcnow(),
                        checkpoint={**row.checkpoint, "outcome": "not_selected"},
                    )
    if not selected.offered:
        return run.block("当前活动没有提供此动作，请核对时段、来源和工具设置")
    run.steps.append("已把本次意愿交给活动模型")
    decision = selected.decision or {}
    if decision:
        fields = {
            "action",
            "kind",
            "caption",
            "image_prompt",
            "source",
            "topic",
            "result",
            "file",
            "format",
            "text",
        }
        run.show(
            "模型返回",
            json.dumps(
                {k: v for k, v in decision.items() if k in fields and isinstance(v, (int, str))},
                ensure_ascii=False,
                indent=2,
            ),
        )
    if decision.get("action") != run.feature:
        return run.result("missed", "模型没有返回所选动作，未执行其他操作")
    obs = selected.observation
    if selected.save_failed:
        return run.result("failed", "作品写入或回读失败")
    if not obs:
        return run.block("未取得执行结果，活动条件或参数可能已变化")
    run.steps.append("已记录实际结果并安排后续活动")
    if run.feature == "creative_draft":
        return run.result(
            "ok",
            "画稿已保存，未生成图片",
            work={"title": "画稿", "text": obs["caption"] + "\n\n" + obs["image_prompt"]},
        )
    if run.feature in {"save_work", "open_work"}:
        try:
            body = local_workshop.saved_text(
                settings.data_dir, settings.actor_id, obs["file"], obs["sha256"]
            )
        except (ValueError, OSError):
            return run.result("failed", "无法回读本次作品版本")
        if run.feature == "open_work":
            run.show("返回给角色的内容" + ("（节选）" if obs.get("truncated") else ""), obs["text"])
        return run.result("ok", obs["summary"], work={"title": obs["file"], "text": body})
    run.show("实际处理", json.dumps(obs, ensure_ascii=False, indent=2))
    status = {"succeeded": "ok", "empty": "ok", "blocked": "blocked"}.get(obs["status"], "failed")
    return run.result(status, activity_search.summary(obs))
