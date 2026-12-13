"""A QQ activity waits for its own receipt; reviewing it never repeats a dispatch."""

from types import SimpleNamespace

import pytest
from sqlalchemy import select

from ling.capabilities import qq_catalog
from ling.capabilities.tools import ToolRisk, ToolSpec
from ling.infra.db import session_scope
from ling.infra.models import (
    ActivityRow,
    ConnectorInstance,
    DeliveryReceiptRow,
    IntentRow,
    Operation,
    OutboxEvent,
    Window,
    utcnow,
)
from ling.kernel import activity_continuity as continuity
from ling.kernel import channel_actions as actions
from ling.kernel.independent_activity import step
from ling.models.router import StreamOutcome
from ling.ports.model import ModelChunk, ToolCall
from tests.integration.test_tools_turn_wiring import _bind_model


@pytest.mark.parametrize("status", ["observed", "succeeded", "denied", "failed"])
async def test_qq_activity_waits_for_one_bound_receipt(logged_in, monkeypatch, status):
    settings = logged_in.app.state.settings
    await _bind_model(logged_in, enabled=True)
    actor, tool = settings.actor_id, "qq_get_group_list"
    async with session_scope() as db:
        db.add(ConnectorInstance(scope="onebot", instance_id="qa_ops", display_name="测试实例"))
        await db.flush()
        db.add(
            Window(
                id="w",
                actor_id=actor,
                persona_id=settings.persona_id,
                subject_id="s",
                title="测试私窗",
                channel="onebot",
                visibility="subject_private",
                origin_status="known",
                origin_scope="onebot",
                origin_instance_id="qa_ops",
                platform_account_ref="800001",
                connector_window_ref="qa:private:200001",
            )
        )
        db.add(
            IntentRow(
                id="i",
                actor_id=actor,
                window_id="w",
                subject_id="s",
                kind="act",
                source_kind="event",
                goal="核对平台结果",
                dedupe_key="i",
                state="handed_off",
            )
        )
        db.add(
            ActivityRow(
                id="a",
                actor_id=actor,
                intent_id="i",
                kind="act",
                state="running",
                origin="tool_receipt",
                checkpoint={"step": 2, "goal": "核对平台结果"},
            )
        )
        await db.flush()
        await actions.set_grants(
            db, actor=actor, window_id="w", revision=0, tools=[tool], target_window_id=None
        )

    async def receiver():
        return "800001"

    async def version(*args, **kwargs):
        return None

    connector = SimpleNamespace(
        configured_account_id="800001", instance_id="qa", verified_recovery_receiver=receiver
    )
    dispatched = []

    async def execute(**kwargs):
        dispatched.append(kwargs["operation_id"])
        return {
            "status": status,
            "safe_summary": "核对结果",
            "evidence_type": "fixture",
            "evidence_ref": "record",
            "data": "不可写入断点",
        }

    monkeypatch.setattr(qq_catalog, "execute_capability", execute)
    monkeypatch.setattr(qq_catalog, "observe_version", version)
    monkeypatch.setattr(
        qq_catalog,
        "capability_specs",
        lambda **kw: [
            ToolSpec(
                tool_id=tool,
                version="1",
                description="读取",
                reversible=False,
                risk=ToolRisk.read_only,
                requires_confirmation=False,
                input_schema={"type": "object"},
            )
        ],
    )

    def resolve(_window):
        return connector

    async def stream(*args, **kwargs):
        assert tool in {t.name for t in kwargs["tools"]}
        yield (
            ModelChunk(tool_call=ToolCall("test", tool, "{}"), tool_call_complete=True),
            StreamOutcome(),
        )
        yield ModelChunk(done=True, finish_reason="tool_calls"), StreamOutcome()

    async def finish(*args, **kwargs):
        yield (
            ModelChunk(delta='{"action":"finish"}', done=True, finish_reason="stop"),
            StreamOutcome(),
        )

    await step(
        settings,
        SimpleNamespace(stream=stream),
        activity_id="a",
        revision=2,
        clock=utcnow,
        capability_resolver=resolve,
    )
    async with session_scope() as db:
        row = await db.get(ActivityRow, "a")
        assert row.state == "paused" and row.checkpoint["step"] == 3
        assert row.attention["waiting_environment"] is True
        obs = row.checkpoint["observation"]
        oid = obs["operation_id"]
        assert obs["operation_step"] == 2 and obs["status"] == "reserved"
        assert not await db.get(OutboxEvent, "step_a_3")
        assert (await db.get(OutboxEvent, "qqact_" + oid)).topic == "qq.action.reserved"
    scope = actions.Scope(actor, "s", "w", "activity:a:2", 1)
    retry = await actions.propose(settings, scope, resolve, tool, {"changed": True})
    assert not dispatched and oid == retry["operation_id"]
    await actions.resume_observed_activity(settings, oid)
    async with session_scope() as db:
        assert (await db.get(ActivityRow, "a")).state == "paused"
    for _ in range(2):
        await actions.dispatch(settings, oid, resolve, decision="execute")
        await actions.resume_observed_activity(settings, oid)
    assert dispatched == [oid]
    async with session_scope() as db:
        row = await db.get(ActivityRow, "a")
        assert row.state == "running" and row.completion_evidence is None
        assert row.attention["waiting_environment"] is False
        obs = row.checkpoint["observation"]
        assert obs["status"] == status and obs["evidence_ref"] == "record" and "data" not in obs
        assert (await db.get(OutboxEvent, "step_a_3")).topic == "activity.intent.step"
        assert await db.scalar(
            select(OutboxEvent.id).where(OutboxEvent.topic == "qq.action.observed")
        )
        assert await continuity.review(db, settings, row, None, utcnow())
        for key, wrong in (
            ("tool", "other"),
            ("operation_step", 1),
            ("summary", "伪造"),
            ("operation_id", "other"),
        ):
            assert await actions.activity_receipt(db, settings, row, {**obs, key: wrong}) != {
                **obs,
                key: wrong,
            }
        async with db.begin_nested() as savepoint:
            await actions.set_grants(
                db, actor=actor, window_id="w", revision=1, tools=[], target_window_id=None
            )
            await db.flush()
            assert not await continuity.reread(db, settings, row, None)
            await savepoint.rollback()
        await db.delete(
            await db.scalar(
                select(DeliveryReceiptRow).where(DeliveryReceiptRow.operation_id == oid)
            )
        )
        await db.flush()
        assert not await continuity.reread(db, settings, row, None)
        assert (await db.get(Operation, oid)).state == status
        await db.rollback()
    await step(
        settings,
        SimpleNamespace(stream=finish),
        activity_id="a",
        revision=3,
        clock=utcnow,
        capability_resolver=resolve,
    )
    async with session_scope() as db:
        row = await db.get(ActivityRow, "a")
        if status in {"observed", "succeeded"}:
            assert row.state == "completed" and row.completion_evidence == "kind=observed;核对结果"
        else:
            assert row.state == "failed" and not row.completion_evidence
    assert dispatched == [oid]
