"""Generate through the ordinary turn coordinator, then deliver once to the bound conversation."""

from __future__ import annotations

import json
from contextlib import suppress

from sqlalchemy import select

from ling.capabilities.channels import connector_for_instance
from ling.capabilities.tools import (
    KNOWLEDGE_SEARCH_TOOL_ID,
    MEMORY_CURRENT_FACT_TOOL_ID,
    MEMORY_EXPERIENCE_TOOL_ID,
    MEMORY_SHARED_ARRANGEMENT_TOOL_ID,
    MEMORY_SOURCE_TOOL_ID,
)
from ling.capabilities.web_search import WEB_SEARCH_TOOL_ID
from ling.domains.proactive.service import ProactivityService
from ling.infra.db import session_scope
from ling.infra.models import (
    Message,
    ProactiveDraftBinding,
    ProactiveOpportunity,
    Window,
    utcnow,
)
from ling.kernel.scheduled_contact import original_expression_recipient
from ling.kernel.turn import Initiative
from ling.settings.user_preferences import load_user_timezone
from ling.settings.window_policy import runtime_window_snapshot

from .catalog import INTENTS, key, latest
from .run import KIND

TOOLS = {
    "web": {WEB_SEARCH_TOOL_ID},
    "knowledge": {KNOWLEDGE_SEARCH_TOOL_ID},
    "memory": {
        MEMORY_SOURCE_TOOL_ID,
        MEMORY_SHARED_ARRANGEMENT_TOOL_ID,
        MEMORY_CURRENT_FACT_TOOL_ID,
        MEMORY_EXPERIENCE_TOOL_ID,
    },
}


async def sequence(db, window):
    return await db.scalar(
        select(Message.sequence)
        .where(
            Message.window_id == window,
        )
        .order_by(Message.sequence.desc())
        .limit(1)
    )


def tool_result(run, initiative):
    required = TOOLS.get(run.feature)
    if not required:
        return None
    calls = [c for c in initiative.executed if c["tool_id"] in required]
    for query in initiative.queries:
        run.show("查询词", query)
    for call in calls:
        run.steps.append(f"{call['tool_id']} · {call['outcome']}")
    returned = False
    for result in initiative.results:
        if result.tool_id in required and result.outcome == "succeeded":
            returned = True
            data = json.loads(result.content).get("data")
            if data:
                with suppress(ValueError):
                    data = json.dumps(json.loads(data), ensure_ascii=False, indent=2)
                run.show("回传给模型的工具结果", data)
    if not calls:
        if not required.intersection(initiative.offered):
            return run.block("当前模型、权限或配置未提供所选工具，未投递")
        return run.result("missed", "模型没有调用所选工具，未投递")
    if calls[-1]["outcome"] in {"failed", "timeout"}:
        return run.result("failed", "工具执行失败，未投递")
    if calls[-1]["outcome"] != "succeeded":
        return run.block("工具未完成，未投递")
    if not returned:
        return run.result("failed", "工具已完成，但没有取得回传给模型的结果")
    return None


async def contact(app, settings, config, run):
    from ling.kernel.initiative import bind_immediate_contact, run_initiative

    from .channel_status import preflight

    t, actor = run.target, settings.actor_id
    snapshot = await runtime_window_snapshot(config, t.window)
    policy = snapshot.config.dialogue
    if not policy.proactive_delivery_enabled:
        return run.block("当前未开启主动投递")
    turn_id = "turn_" + run.id
    async with session_scope() as db:
        recipient = await original_expression_recipient(
            db, actor=actor, window_id=t.window, subject_id=t.subject, now=utcnow()
        )
        if not recipient:
            return run.block("联系授权已变化或主动分享已暂停")
        window = await db.get(Window, t.window)
        token = key(actor, recipient, window.persona_id)
        query = ""
        if t.source:
            message = await latest(db, window)
            if not message or message.id != t.source:
                return run.block("最近来信已变化")
            query = message.text
            token = key(token, message.id, query)
        if token != t.id:
            return run.block("联系目标已经变化")
        conn, problem = await preflight(app, window, db)
        if problem:
            return run.block(problem)
        tz, _ = await load_user_timezone(db, subject_id=t.subject, env=settings.user_timezone)
        gate = await ProactivityService(db, actor_id=actor, policy=policy).gate(
            subject_id=t.subject, channel_can_proactive=True, subject_timezone=tz, now=utcnow()
        )
        if not gate.allowed:
            return run.block("；".join(gate.reasons))
        watermark = await sequence(db, t.window)
    run.steps.append("已核对目标、主动联系授权、勿扰和额度")

    async def current():
        async with session_scope() as db:
            person = await original_expression_recipient(
                db, actor=actor, window_id=t.window, subject_id=t.subject, now=utcnow()
            )
            if person != recipient or await sequence(db, t.window) != watermark:
                return False
            if t.source:
                msg = await latest(db, await db.get(Window, t.window))
                if not msg or msg.id != t.source or msg.text != query:
                    return False
            return True

    async def selected(channel, window_ref, *, instance_key=None):
        if (
            channel == window.channel
            and window_ref == window.platform_reference
            and instance_key is not None
            and instance_key == window.trusted_instance_key
            and connector_for_instance(app, *instance_key) is conn
        ):
            return conn
        return None

    initiative = Initiative(INTENTS[run.feature])
    runtime = app.state.chat_runtime(
        settings, app.state.router, initiative=initiative, deliver_gate=current
    )
    await runtime.refresh()
    coordinator = runtime.coordinator(snapshot.persona)
    run.called = True
    terminal, staged = await run_initiative(
        coordinator, window=window, snapshot=snapshot, turn_id=turn_id, initiative=initiative,
        query=query, channel_capabilities=conn.capabilities() if conn else None,
    )
    if terminal in {"turn.timeout", "turn.checking"}:
        return run.result("unknown", "对话尚未确认完成，未进入投递")
    run.steps.append("角色已进入对话处理")
    if not await current():
        return run.block("联系授权或会话内容已变化，未投递")
    if terminal == "turn.failed":
        from ling.infra.models import Turn
        from ling.ops.diagnostics import turn_failure_text

        async with session_scope() as db:
            failed = await db.get(Turn, turn_id)
            return run.result("failed", turn_failure_text(failed.error_code if failed else None) + "，未投递")
    if terminal != "turn.completed":
        return run.block("对话已中止，未投递")
    if staged:
        run.show("模型返回", staged.text)
        run.show("模型", staged.model_label)
    if invalid := tool_result(run, initiative):
        return invalid
    if staged and staged.incomplete:
        return run.result("failed", f"{staged.incomplete}，未投递")
    if not staged or not staged.text.strip():
        return run.result("missed", "对话没有产生可投递的回复")
    await bind_immediate_contact(
        opportunity_id=run.id, reason_code=KIND, window=window, recipient=recipient,
        snapshot=snapshot, watermark=watermark, turn_id=turn_id, initiative=initiative, reply=staged,
    )
    run.dispatching = True
    await app.state.proactive_dispatch({}, contact_connector=selected, only_opportunity_id=run.id)
    async with session_scope() as db:
        row = await db.get(ProactiveOpportunity, run.id, with_for_update=True)
        if row.state in {"sent", "failed", "uncertain"} and row.last_gate_allowed is not False:
            run.show(
                "投递方式", f"{window.channel} · " + ("语音" if staged.chose_voice else "文字")
            )
        if row.state == "sent":
            run.show("已提交的语音正文" if staged.chose_voice else "已提交的消息", row.draft_text)
        run.show("投递回执", row.delivery_state or row.state)
        if row.state == "sent":
            run.steps.append("已通过正常投递流程")
            if window.channel == "web":
                return run.result("ok", "已写入 Web 会话")
            binding = await db.get(ProactiveDraftBinding, run.id)
            meta = binding.snapshot if binding else {}
            if meta.get("parts_total"):
                summary = f"平台已接受 {meta['parts_confirmed']}/{meta['parts_total']} 段"
                if meta.get("projection_pending"):
                    summary += "，会话记录待补记"
                return run.result("ok", summary)
            return run.result("ok", "平台已接受消息")
        if row.state == "failed" and row.last_gate_allowed is False:
            return run.block("；".join(row.last_gate_reasons or []) or "未通过投递复核")
        if row.state == "failed":
            return run.result("failed", row.rejected_reason or "平台未确认接收，请核对投递记录")
        if row.state in {"uncertain", "dispatching"}:
            return run.result("unknown", row.rejected_reason or "平台回执尚未确认，请勿重复投递")
        if row.state in {"candidate", "bound_candidate"}:
            row.state = "rejected"
        row.draft_text = None
        return run.block("；".join(row.last_gate_reasons or []) or "未通过投递前复核")
