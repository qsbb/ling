"""One real decision at a private activity boundary, followed by normal continuation."""

from __future__ import annotations

import json

from sqlalchemy import select

from ling.domains.activity.service import ActivityService
from ling.domains.agenda.timeline import boundary_view
from ling.domains.desktop import local_workshop
from ling.domains.evidence_kinds import schedule_choice
from ling.domains.intent.service import IntentService
from ling.infra.db import session_scope
from ling.infra.models import ActivityRow, IntentRow, utcnow
from ling.kernel import (
    activity_continuity,
    activity_creative,
    activity_search,
    independent_activity,
    schedule_activity,
)
from ling.kernel.work import boundaries
from ling.models.call_evidence import track_calls

from .catalog import INTENTS


async def _private_slot(db, actor, now):
    # Refinements describe the current step. Only the original occurrence owns the choice.
    view = await boundary_view(db, actor_id=actor, now=now)
    original = view.occurrence
    if not original:
        return None
    source = await ActivityService(db, actor_id=actor).activity_for_segment(original.segment_id)
    if (
        not source
        or source.origin != "simulated"
        or not source.is_active
        or source.ended_at
        or not source.started_at
        or not original.start_at <= source.started_at <= now
        or schedule_choice(source) not in {"simulate", "body"}
        or not await schedule_activity.sources_valid(db, actor, source, now)
    ):
        return None
    step = view.steps[-1] if view.steps else original
    if not await activity_creative.own_slot(db, actor, step.segment_id):
        return None
    return original


async def _slot_conditions(db, actor, now):
    """Read the same gates for the page and again at execution, without starting an activity."""
    from ling.domains.presence.body import rest

    issues = []
    if not await boundaries.attention(db, actor, now):
        state = await rest(db, actor, now)
        issues.append({"sleep": "角色正在睡觉", "rest": "角色正在休息"}.get(state.mode, "角色正在对话"))
    segment = await _private_slot(db, actor, now)
    if not segment:
        issues.append("当前没有可用的独处时段")
    return segment, issues


async def _conditions(db, settings, now):
    segment, issues = await _slot_conditions(db, settings.actor_id, now)
    desk = local_workshop.inspect_desk(settings.data_dir, settings.actor_id)
    save = desk.read_error or desk.write_error
    read = desk.read_error or ("" if desk.files else "作品区还没有旧作")
    return segment, {
        "save_work": ([save] if save else []) + issues,
        "open_work": ([read] if read else []) + issues,
        "creative_draft": issues,
        "public_search": issues,
    }


async def activity_issues(settings):
    async with session_scope() as db:
        _, issues = await _conditions(db, settings, utcnow())
    return {feature: "。".join(reasons) for feature, reasons in issues.items() if reasons}


async def _start(settings, run):
    now, actor = utcnow(), settings.actor_id
    async with session_scope() as db:
        if run.feature == "public_open":
            if not await boundaries.attention(db, actor, now):
                return "角色正在休息或对话，暂时无法检索"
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
            return "当前没有可继续阅读的检索结果"
        if run.feature == "public_search":
            segment, issues = await _slot_conditions(db, actor, now)
        else:
            segment, by_feature = await _conditions(db, settings, now)
            issues = by_feature[run.feature]
        if issues:
            return "。".join(issues)
        intents = IntentService(db, actor_id=actor)
        item = await intents.propose(
            goal=INTENTS[run.feature],
            source_kind="self",
            source_ref="segment:" + segment.segment_id,
            kind="act",
            visibility="actor_private",
            not_before=now,
            expires_at=segment.end_at,
            dedupe_key=run.id,
        )
        if not item:
            return "当前活动未能接受新的意愿，请刷新后查看活动状态"
        ref = await ActivityService(db, actor_id=actor).accept_intent(item, now=now, enqueue=False)
        await intents.handed_off(item.intent_id, ref)
        return ref.removeprefix("activity:"), 0


async def activity(app, settings, run):
    boundary = await _start(settings, run)
    if isinstance(boundary, str):
        return run.block(boundary)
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
    if selected.work_error:
        return run.result("failed", selected.work_error)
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
        except (ValueError, OSError) as exc:
            return run.result("failed", local_workshop.failure_reason(exc, "open_work"))
        if run.feature == "open_work":
            run.show("返回给角色的内容" + ("（节选）" if obs.get("truncated") else ""), obs["text"])
        return run.result("ok", obs["summary"], work={"title": obs["file"], "text": body})
    run.show("实际处理", json.dumps(obs, ensure_ascii=False, indent=2))
    status = {"succeeded": "ok", "empty": "ok", "blocked": "blocked"}.get(obs["status"], "failed")
    return run.result(status, activity_search.summary(obs))
