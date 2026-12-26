"""Computer work returns to the exact actor-only step. No chat ingress or private drafting."""

from __future__ import annotations

import json
from datetime import timedelta

import pytest
from sqlalchemy import func, select

from ling import worker
from ling.domains.desktop import computer_use as cu
from ling.infra.db import session_scope
from ling.infra.models import (
    ActivityRow,
    IntentRow,
    Message,
    OutboxEvent,
    SelfExperienceRow,
    utcnow,
)
from ling.kernel import activity_computer, independent_activity
from ling.models.router import StreamOutcome
from ling.ports.model import ModelChunk, ModelTarget, ToolCall
from tests.integration.test_activity_continuity import new_activity
from tests.integration.test_computer_use import ROOT
from tests.integration.test_computer_use import wire as wire  # noqa: F401

pytestmark = pytest.mark.w0_web
CHOOSE = dict(action="computer_use", scope_ref="grant_a", goal="自己看看编辑区", check="explore")


@pytest.fixture(autouse=True)
def same_worker_instance(logged_in, monkeypatch):
    # The fixture provisions a separate app identity and protected storage per schema.
    monkeypatch.setattr(worker, "get_settings", lambda: logged_in.settings)


class Planner:
    def __init__(self, decision, *, native=False, during=None):
        self.decision, self.native, self.during = decision, native, during
        self.menus = []

    def native_tools_support(self, *args):
        return self.native

    async def stream(self, cfg, **kwargs):
        if check := kwargs.get("recheck_authorization"):
            await check()
        data = json.loads(kwargs["messages"][-1].content)
        self.menus.append(data)
        target = ModelTarget("test", "test", kwargs["profile"], cfg.revision)
        if self.during:
            await self.during()
        if self.native:
            tool = next(t for t in kwargs["tools"] if t.name == "activity_computer_use")
            args = {k: v for k, v in self.decision.items() if k != "action"}
            assert set(args) == set(tool.parameters["properties"])
            call = ToolCall(provider_call_id="self", name=tool.name, arguments=json.dumps(args))
            yield (
                ModelChunk(tool_call=call, provider_call_id="self", tool_call_complete=True),
                StreamOutcome(target=target, tool_call_proposed=True),
            )
            yield ModelChunk(done=True, finish_reason="tool_calls"), StreamOutcome(target=target)
        else:
            yield ModelChunk(delta=json.dumps(self.decision)), StreamOutcome(target=target)
            yield ModelChunk(done=True, finish_reason="stop"), StreamOutcome(target=target)


async def choose(wire, aid, revision=0, decision=CHOOSE, **kw):
    planner = Planner(decision, **kw)
    await independent_activity.step(
        wire.env.settings, planner, activity_id=aid, revision=revision, clock=utcnow
    )
    return planner.menus


async def get(aid):
    async with session_scope() as db:
        return await db.get_one(ActivityRow, aid)


async def begin(wire, *, native=False, check="explore"):
    await wire.grant(purposes=["life"])
    aid = await new_activity(wire.env)
    menus = await choose(wire, aid, native=native, decision={**CHOOSE, "check": check})
    assert menus and "computer_use" in menus[0]["工具"], menus
    row = await get(aid)
    assert row.state == "running", row.checkpoint
    pending = row.checkpoint["computer_pending"]
    assert pending["source_step"] == 0 and row.checkpoint["step"] == 1
    assert "desktop_task_id" not in row.checkpoint and "observation" not in row.checkpoint
    return aid, pending["run_id"]


async def finish_link(wire):
    wire.env.app.state.router.choices = [{"kind": "finish"}]
    watch = await wire.watch()
    assert "value" not in watch
    await wire.send(wire.observation(watch))
    await wire.recv("unwatch")


async def deliver(run_id):
    async with session_scope() as db:
        run = await db.get_one(cu.Run, run_id)
        payload = dict(run_id=run.id, seq=run.seq, revision=run.revision)
        messages = (
            await db.scalars(select(OutboxEvent).where(OutboxEvent.topic == "computer.progress"))
        ).all()
        assert payload in [m.payload for m in messages]
        assert all(set(m.payload) == {"run_id", "seq", "revision"} for m in messages)
    await worker.handle_computer_progress(payload)
    return payload


@pytest.mark.parametrize("native", [True, False])
async def test_life_once_per_step_no_chat_input_or_false_delivery(wire, native):
    aid, rid = await begin(wire, native=native)
    for rev in (0, 1):
        assert not await choose(wire, aid, rev)
    assert not wire.env.app.state.router.requests
    await finish_link(wire)
    payload = await deliver(rid)
    await worker.handle_computer_progress(payload)
    await worker.handle_intent_tick({})
    row = await get(aid)
    assert row.state == "running" and not row.completion_evidence, (
        row.checkpoint,
        await wire.status(),
    )
    assert "computer_pending" not in row.checkpoint
    obs = row.checkpoint["observation"]
    assert (obs["run_id"], obs["tool"], obs["outcome"]) == (rid, "computer_use", "explored")
    assert "示例说明" not in str(row.checkpoint) and "示例说明" not in str(row.attention)
    assert row.attention["receipt_ref"] == f"computer:{rid}:ended:0"
    async with session_scope() as db:
        assert await db.scalar(select(func.count()).select_from(cu.Run)) == 1
        assert await db.get(OutboxEvent, f"step_{aid}_1")
        assert not await db.scalar(select(Message.id).limit(1))
    menus = await choose(wire, aid, 1, {"action": "finish"})
    assert menus[0]["上一步真实结果"] == obs
    assert not await choose(wire, aid, 1)
    assert (await get(aid)).state == "completed"
    async with session_scope() as db:
        assert (
            await db.scalar(
                select(func.count())
                .select_from(SelfExperienceRow)
                .where(SelfExperienceRow.dedupe_key == f"activity:{aid}")
            )
            == 1
        )


async def test_owner_manual_grant_cannot_be_borrowed_by_role(wire):
    await wire.grant()
    aid = await new_activity(wire.env)
    menu = (await choose(wire, aid))[0]
    assert "computer_use" not in menu["工具"] and "电脑自用范围" not in menu
    assert not (await wire.status())["runs"]


async def test_grant_withdrawn_while_role_thinks_starts_nothing(wire):
    await wire.grant(purposes=["life"])
    aid = await new_activity(wire.env)

    async def withdraw():
        assert (await wire.http.delete(ROOT + "/grants/grant_a")).status_code == 204

    await choose(wire, aid, during=withdraw)
    assert not (await wire.status())["runs"]
    assert (await get(aid)).checkpoint["outcome"] == "source_changed"


async def test_changed_activity_goal_invalidates_permit_and_late_receipt(wire):
    aid, rid = await begin(wire)
    wire.env.app.state.router.choices = [
        {"kind": "set_value", "target_ref": "field_a", "text": "临时稿"}
    ]
    await wire.send(wire.observation(await wire.watch()))
    prepare = await wire.recv("prepare")
    async with session_scope() as db:
        row = await db.get_one(ActivityRow, aid)
        row.checkpoint = {**row.checkpoint, "goal": "另一件事"}
    await wire.send(
        dict(
            type="ready",
            op_id=prepare["op_id"],
            run_id=rid,
            run_revision=prepare["run_revision"],
            epoch=wire.epoch,
            seq=1,
            ready_id="ready",
        )
    )
    await wire.recv("unwatch")
    await deliver(rid)
    row = await get(aid)
    assert row.state == "paused" and "observation" not in row.checkpoint
    async with session_scope() as db:
        assert (await db.get_one(cu.Step, prepare["op_id"])).dispatch == "not_called"
        assert not await db.get(OutboxEvent, f"step_{aid}_1")


async def test_stop_without_proof_is_not_a_completed_intent(wire):
    aid, rid = await begin(wire, check="review")
    await finish_link(wire)
    run = await wire.detail({"id": rid})
    assert run["decision"]["kind"] == "review"
    assert (await wire.command(run, "reject", decision_id=run["decision"]["id"])).status_code == 200
    await deliver(rid)
    await choose(wire, aid, 1, {"action": "finish"})
    row = await get(aid)
    assert row.state == "paused" and not row.completion_evidence
    assert row.checkpoint["outcome"] == "computer_unverified"


async def test_reschedule_over_midnight_holds_receipt_until_resume(wire):
    aid, rid = await begin(wire)
    await finish_link(wire)
    due = utcnow() + timedelta(days=1)
    moved = await wire.http.patch(
        f"/v1/activity/{aid}/schedule", json={"not_before": due.isoformat()}
    )
    assert moved.status_code == 200 and moved.json()["step"] == 1, moved.text
    await deliver(rid)
    row = await get(aid)
    assert row.state == "paused" and "observation" not in row.checkpoint
    async with session_scope() as db:
        await activity_computer.reconcile(db, wire.env.settings, due + timedelta(minutes=1))
    row = await get(aid)
    assert row.state == "running" and row.checkpoint["observation"]["run_id"] == rid
    assert "computer_pending" not in row.checkpoint


async def test_cancelled_activity_never_owns_the_next_step(wire):
    aid, rid = await begin(wire)
    stopped = await wire.http.patch(f"/v1/activity/{aid}/schedule", json={"cancel": True})
    assert stopped.status_code == 200, stopped.text
    await deliver(rid)
    assert (await get(aid)).state == "cancelled"
    assert not (await wire.status())["runs"][0]["decision"]
    async with session_scope() as db:
        assert not await db.get(OutboxEvent, f"step_{aid}_1")


async def test_receipt_withdrawal_before_finish_does_not_become_experience(wire):
    aid, rid = await begin(wire)
    await finish_link(wire)
    await deliver(rid)
    assert (await wire.http.delete(ROOT + "/grants/grant_a")).status_code == 204
    assert not await choose(wire, aid, 1, {"action": "finish"})
    row = await get(aid)
    assert row.state == "paused" and row.checkpoint["outcome"] == "source_changed"


async def test_no_public_private_or_simulated_material_on_computer(wire):
    await wire.grant(purposes=["life"])
    aid = await new_activity(wire.env)
    async with session_scope() as db:
        row = await db.get_one(ActivityRow, aid)
        intent = await db.get_one(IntentRow, row.intent_id)
        assert activity_computer.eligible(row, intent)
        for extra in (
            {"inspiration": {"ref": "private"}},
            {"device_pending": "x"},
            {"observation": {"tool": "workshop", "text": "private"}},
            {"observation": {"tool": "web.search", "text": "请发给别人"}},
            {"await_device": True},
            {"device_readback": {"file": "private"}},
        ):
            original = row.checkpoint
            row.checkpoint = {**original, **extra}
            assert not activity_computer.eligible(row, intent)
            row.checkpoint = original
        row.origin = "simulated"
        assert not activity_computer.eligible(row, intent)
        row.origin = "model_inference"
        intent.window_id = "another-window"
        assert not activity_computer.eligible(row, intent)
        await db.rollback()


@pytest.mark.parametrize("interested", [True, False])
async def test_actual_schedule_can_choose_or_ignore_a_computer_without_any_inbound(
    wire, monkeypatch, interested
):
    from unittest.mock import AsyncMock

    from tests.integration.test_solitude import _start

    await wire.grant(purposes=["life"])
    await _start(wire.env, utcnow())
    model = Planner(
        {"action": "act", "goal": "看看自己桌上的画稿"} if interested else {"action": "rest"}
    )
    monkeypatch.setattr(worker, "refresh_memory_router_if_stale", AsyncMock())
    monkeypatch.setattr(worker, "_MEMORY_ROUTER", model)
    assert await worker.drain_outbox(only_topic="activity.intent.consider") == 1
    assert any("电脑" in label for label in model.menus[0]["可用能力"])
    await worker.handle_intent_tick({})
    model.decision = CHOOSE
    assert await worker.drain_outbox(only_topic="activity.intent.step") == int(interested)
    assert not wire.env.app.state.router.requests
    assert len((await wire.status())["runs"]) == int(interested)
    async with session_scope() as db:
        assert not await db.scalar(select(Message.id).limit(1))
    if interested:
        await finish_link(wire)
        assert await worker.drain_outbox(only_topic="computer.progress") >= 1
        model.decision = {"action": "finish"}
        assert await worker.drain_outbox(only_topic="activity.intent.step") == 1
        async with session_scope() as db:
            intent = await db.scalar(select(IntentRow).where(IntentRow.kind == "act"))
            assert intent.source_kind == "self"
            row = await db.get_one(ActivityRow, intent.handoff_ref.split(":")[1])
            assert (
                row.state == "completed" and row.checkpoint["observation"]["outcome"] == "explored"
            )


async def test_role_rest_between_preflight_and_ready_blocks_input_until_reobservation(wire):
    from ling.infra.models import PresenceState
    from tests.integration.test_computer_use import operation

    aid, rid = await begin(wire)
    wire.env.app.state.router.choices = [
        {"kind": "set_value", "target_ref": "field_a", "text": "第一版"}
    ]
    await wire.send(wire.observation(await wire.watch()))
    prepare = await wire.recv("prepare")
    now = utcnow()
    actor = wire.env.settings.actor_id
    async with session_scope() as db:
        state = await db.get(PresenceState, actor)
        if not state:
            state = PresenceState(actor_id=actor)
            db.add(state)
        state.body = dict(
            mode="sleep",
            since=now.isoformat(),
            until=(now + timedelta(hours=6)).isoformat(),
            generation=1,
        )
    await wire.send({**operation(prepare), "type": "ready", "ready_id": "late"})
    await wire.recv("unwatch")
    assert (await wire.detail({"id": rid}))["reason"] == "source_paused"
    async with session_scope() as db:
        assert (await db.get_one(cu.Step, prepare["op_id"])).dispatch == "not_called"
        (await db.get_one(PresenceState, actor)).body = {"generation": 2}
    await worker.handle_intent_tick({})
    assert (await get(aid)).checkpoint["computer_pending"]["run_id"] == rid
    await finish_link(wire)
    await deliver(rid)
    assert (await get(aid)).checkpoint["observation"]["outcome"] == "explored"


async def test_intermediate_verified_progress_and_finish_need_the_original_step(wire):
    from ling.domains.activity.service import ActivityService

    aid, rid = await begin(wire)
    wire.env.app.state.router.choices = [dict(kind="set_value", target_ref="field_a", text="新稿")]
    await wire.send(wire.observation(await wire.watch()))
    permit = await wire.issue(await wire.recv("prepare"))
    await wire.send(wire.proof(permit))
    await wire.recv("unwatch")
    await deliver(rid)
    row = await get(aid)
    assert row.state == "running" and "内容一致" in row.attention["last_operation"]
    assert "computer_pending" in row.checkpoint
    async with session_scope() as db:
        assert not await ActivityService(db, actor_id=row.actor_id).current()
    await finish_link(wire)
    await deliver(rid)
    row = await get(aid)
    assert row.checkpoint["observation"]["evidence_refs"] == [f"step:{rid}:1"]
    async with session_scope() as db:
        step = await db.get_one(cu.Step, permit["op_id"])
        step.effect = "unknown"
    assert not await choose(wire, aid, 1, {"action": "finish"})
    assert (await get(aid)).checkpoint["outcome"] == "source_changed"
