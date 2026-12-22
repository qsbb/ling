"""Generate through the ordinary turn coordinator, then deliver once to the bound conversation."""

from __future__ import annotations

import json
from contextlib import suppress
from datetime import timedelta
from uuid import uuid4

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
from ling.domains.conversation.service import ReplyReceiptTarget
from ling.domains.proactive.binding import snapshot_metadata, target_fingerprint
from ling.domains.proactive.service import ProactivityService
from ling.infra.db import session_scope
from ling.infra.models import (
    Message,
    ProactiveDraftBinding,
    ProactiveOpportunity,
    Turn,
    Window,
    utcnow,
)
from ling.kernel.platform_turn import platform_events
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


def connector_for(app, window):
    instance = window.trusted_instance_key
    if not instance or not window.platform_reference:
        return None
    conn = connector_for_instance(app, *instance)
    if not conn or not getattr(conn, "_ling_runtime_active", True):
        return None
    caps = conn.capabilities()
    if not (caps.enabled and caps.supports_private and caps.supports_proactive):
        return None
    if window.platform_account_ref and window.platform_account_ref != getattr(
        conn, "configured_account_id", None
    ):
        return None
    return conn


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
    from ling.kernel.bridge import TURN_WAIT_TIMEOUT_SECONDS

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
        conn = connector_for(app, window) if window.channel != "web" else None
        if not conn and window.channel != "web":
            return run.block("选定的连接器不可用或不支持主动私聊")
        tz, _ = await load_user_timezone(db, subject_id=t.subject, env=settings.user_timezone)
        gate = await ProactivityService(db, actor_id=actor, policy=policy).gate(
            subject_id=t.subject, channel_can_proactive=True, subject_timezone=tz, now=utcnow()
        )
        if not gate.allowed:
            return run.block("；".join(gate.reasons))
        watermark = await sequence(db, t.window)
        db.add(
            Turn(
                id=turn_id,
                window_id=t.window,
                client_turn_id=run.id,
                config_revision=snapshot.config.revision,
            )
        )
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
            and instance_key == window.trusted_instance_key
            and connector_for(app, window) is conn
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
    queue = await coordinator.run_turn(
        window_id=t.window,
        subject_id=t.subject,
        turn_id=turn_id,
        user_text=query,
        config=snapshot.config,
        persona_id=snapshot.persona,
        channel_capabilities=conn.capabilities() if conn else None,
    )
    staged = None
    terminal = None
    async for event in platform_events(
        queue,
        target=ReplyReceiptTarget(t.window, turn_id, 1, None),
        actor_id=actor,
        subject_id=t.subject,
        timeout=TURN_WAIT_TIMEOUT_SECONDS,
    ):
        if event.event in {"turn.timeout", "turn.checking"}:
            return run.result("unknown", "对话尚未确认完成，未进入投递")
        if event.event in {"turn.completed", "turn.failed", "turn.stopped"}:
            terminal = event.event
            staged = event.data.get("staged_reply")
    run.steps.append("角色已进入对话处理")
    if not await current():
        return run.block("联系授权或会话内容已变化，未投递")
    if terminal == "turn.failed":
        return run.result("failed", "对话处理失败，未投递")
    if terminal != "turn.completed":
        return run.block("对话已中止，未投递")
    if staged:
        run.show("模型返回", staged.text)
        run.show("模型", staged.model_label)
    if invalid := tool_result(run, initiative):
        return invalid
    if not staged or not staged.text.strip():
        return run.result("missed", "对话没有产生可投递的回复")
    async with session_scope() as db:
        db.add(
            ProactiveOpportunity(
                id=run.id,
                actor_id=actor,
                subject_id=t.subject,
                kind="check_in",
                reason=initiative.wish,
                reason_code=KIND,
                state="bound_candidate",
                expires_at=utcnow() + timedelta(minutes=5),
                draft_text=staged.text,
                output_modality="voice" if staged.chose_voice else "text",
                target_window_id=t.window,
                source_consent_revision=recipient.revision,
                source_target_fingerprint=recipient.fingerprint,
                source_event_id=turn_id,
                dedupe_key=run.id,
            )
        )
        await db.flush()
        db.add(
            ProactiveDraftBinding(
                opportunity_id=run.id,
                claim_token=uuid4().hex,
                state="ready",
                target_window_id=t.window,
                snapshot={
                    **snapshot_metadata(snapshot),
                    "target_fingerprint": target_fingerprint(window),
                    "last_sequence": watermark,
                    "turn_sources": list(staged.context_sources),
                },
            )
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
            return run.result(
                "ok", "已写入 Web 会话" if window.channel == "web" else "平台已接受消息"
            )
        if row.state == "failed" and row.last_gate_allowed is False:
            return run.block("；".join(row.last_gate_reasons or []) or "未通过投递复核")
        if row.state == "failed":
            return run.result("failed", "投递失败，请核对连接器和平台回执")
        if row.state in {"uncertain", "dispatching"}:
            return run.result("unknown", "平台回执尚未确认，请勿重复投递")
        if row.state in {"candidate", "bound_candidate"}:
            row.state = "rejected"
        row.draft_text = None
        return run.block("；".join(row.last_gate_reasons or []) or "未通过投递前复核")
