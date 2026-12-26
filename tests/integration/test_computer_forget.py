"""Owner can withdraw one retained observation. Descendants lose it, peers keep theirs."""

from datetime import timedelta

import pytest
from sqlalchemy import select

from ling import worker
from ling.domains.desktop import computer_use as cu
from ling.domains.intent.service import IntentService
from ling.infra.db import session_scope
from ling.infra.models import ActivityRow, utcnow
from ling.kernel import computer_readings
from tests.integration.test_computer_activity import choose, deliver, get
from tests.integration.test_computer_activity import same_worker_instance as same_worker_instance
from tests.integration.test_computer_readings import (
    CHOICE,
    DISPLAY,
    IDEA,
    OTHER,
    REFLECT,
    WITH_THOUGHT,
    notice,
    private_step,
    reading,
)
from tests.integration.test_computer_use import ROOT
from tests.integration.test_computer_use import wire as wire

pytestmark = pytest.mark.w0_web
NOTES = ROOT + "/grants/grant_a/readings"


async def retain_another(wire):
    async with session_scope() as db:
        item = await IntentService(db, actor_id=wire.env.settings.actor_id).propose(
            kind="act",
            goal="明天复查灯塔",
            source_kind="event",
            source_ref="lighthouse",
            visibility="actor_private",
        )
    await worker.handle_intent_tick({})
    async with session_scope() as db:
        aid = await db.scalar(select(ActivityRow.id).where(ActivityRow.intent_id == item.intent_id))
    await choose(wire, aid, decision=CHOICE)
    rid = (await get(aid)).checkpoint["computer_pending"]["run_id"]
    wire.env.app.state.router.choices = [WITH_THOUGHT, {"thought": "灯塔还在吗"}]
    await wire.send(notice(wire, await wire.watch()))
    await wire.recv("unwatch")
    await deliver(rid)
    return aid, rid


async def test_remove_exact_lineage_and_interrupt_next_goal_without_ending_grant(wire):
    aid, root = await reading(wire)
    await deliver(root)
    other, peer = await retain_another(wire)
    await private_step(wire, aid, {**CHOICE, "goal": IDEA})
    child = (await get(aid)).checkpoint["computer_pending"]["run_id"]
    wire.env.app.state.router.choices = [REFLECT]
    await wire.send(notice(wire, await wire.watch()))
    await wire.recv("unwatch")
    await deliver(child)
    await private_step(wire, aid, {**CHOICE, "goal": IDEA}, rev=2)
    active = (await get(aid)).checkpoint["computer_pending"]["run_id"]
    await wire.close()
    listed = await wire.http.get(NOTES)
    assert listed.is_success and listed.headers["cache-control"] == "no-store"
    assert [item["id"] for item in listed.json()] == [child, peer, root]
    assert all(set(item) == {"id", "recorded_at", "expires_at"} for item in listed.json())
    assert all(value not in listed.text for value in (DISPLAY, IDEA, OTHER, "灯塔", aid))
    removed = await wire.http.delete(f"{NOTES}/{root}")
    assert removed.is_success, removed.text
    assert removed.json() == {"removed": 2, "stopped": 1, "awaiting_receipt": False}
    again = await wire.http.delete(f"{NOTES}/{root}")
    assert again.json() == {"removed": 0, "stopped": 0, "awaiting_receipt": False}
    assert [item["id"] for item in (await wire.http.get(NOTES)).json()] == [peer]
    async with session_scope() as db:
        for key in [root, child, active]:
            run = await db.get_one(cu.Run, key)
            assert run.state == "ended" and not run.sealed
        assert not (await db.get_one(cu.Grant, "grant_a")).revoked_at
        note = await computer_readings.recall(
            db, wire.env.settings, await db.get_one(ActivityRow, other), utcnow()
        )
        assert note and note.run_id == peer
    await deliver(active)
    assert (await get(aid)).checkpoint["outcome"] == "source_changed"


async def test_discarded_during_planning_cannot_spawn_a_follow_up(wire):
    aid, rid = await reading(wire)
    await deliver(rid)

    async def discard():
        response = await wire.http.delete(f"{NOTES}/{rid}")
        assert response.is_success and response.json()["removed"] == 1

    menus = await private_step(wire, aid, {**CHOICE, "goal": IDEA}, during=discard)
    assert DISPLAY in str(menus)
    row = await get(aid)
    assert row.state == "paused" and "computer_pending" not in row.checkpoint
    assert IDEA not in str(row.__dict__)
    assert not (await wire.http.get(NOTES)).json()


async def test_no_material_lookup_from_wrong_grant_old_page_or_different_owner(wire):
    aid, rid = await reading(wire)
    await wire.grant(
        "grant_b",
        mode="read",
        purposes=["life"],
        remember_until=(utcnow() + timedelta(hours=1)).isoformat(),
    )
    other = NOTES.replace("grant_a", "grant_b")
    assert (await wire.http.get(other)).json() == []
    assert (await wire.http.delete(f"{other}/{rid}")).status_code == 404
    legacy = {"Accept": "application/json"}
    assert not (await wire.http.get(NOTES, headers=legacy)).is_success
    assert not (await wire.http.delete(f"{NOTES}/{rid}", headers=legacy)).is_success
    async with session_scope() as db:
        grant = await db.get_one(cu.Grant, "grant_a")
        grant.owner = "different"
    assert (await wire.http.get(NOTES)).status_code == 404
    assert (await wire.http.delete(f"{NOTES}/{rid}")).status_code == 404
    async with session_scope() as db:
        assert (await db.get_one(cu.Run, rid)).sealed


@pytest.mark.parametrize("issued", [False, True])
async def test_discard_during_input_respects_permit_boundary_and_late_receipt(wire, issued):
    aid, root = await reading(wire, mode="operate")
    await deliver(root)
    await private_step(wire, aid, {**CHOICE, "goal": IDEA})
    active = (await get(aid)).checkpoint["computer_pending"]["run_id"]
    wire.env.app.state.router.choices = [{"kind": "invoke", "target_ref": "more"}]
    watch = await wire.watch()
    await wire.send(
        wire.observation(
            watch,
            targets=[
                dict(
                    target_ref="more",
                    state_ref="on",
                    role="Button",
                    name="翻页",
                    actions=["invoke"],
                )
            ],
        )
    )
    prepared = await wire.recv("prepare")
    if issued:
        permit = await wire.issue(prepared)
    requested = await wire.http.delete(f"{NOTES}/{root}")
    assert requested.json() == {"removed": 1, "stopped": 1, "awaiting_receipt": issued}
    async with session_scope() as db:
        run = await db.get_one(cu.Run, active)
        assert not run.sealed and not run.decision
        assert run.state == ("stopping" if issued else "ended")
        assert cu.owns_input(await db.get_one(cu.Device, run.actor_id), run) == issued
    if issued:
        await wire.send(
            {
                **wire.proof(permit),
                "dispatch": "returned",
                "effect": "observed",
                "proof": "control_changed",
            }
        )
    else:
        await wire.pulse()
    await wire.recv("unwatch")
    async with session_scope() as db:
        run = await db.get_one(cu.Run, active)
        assert run.state == "ended" and run.reason == "source_changed"
        step = await db.get_one(cu.Step, prepared["op_id"])
        assert step.dispatch == ("returned" if issued else "not_called")
        assert not cu.owns_input(await db.get_one(cu.Device, run.actor_id), run)
    await deliver(active)
    assert (await get(aid)).state == "paused"


async def test_withdraw_during_comparison_prevents_late_recording(wire):
    aid, rid = await reading(wire)
    await deliver(rid)
    await private_step(wire, aid, {**CHOICE, "goal": "再看一眼公告"})
    active = (await get(aid)).checkpoint["computer_pending"]["run_id"]

    async def discard():
        response = await wire.http.delete(f"{NOTES}/{rid}")
        assert response.is_success and response.json()["removed"] == 1
        return WITH_THOUGHT

    router = wire.env.app.state.router
    router.choices = [discard]
    await wire.send(notice(wire, await wire.watch()))
    await wire.recv("unwatch")
    assert DISPLAY in router.requests[-1]["messages"][-1].content
    assert not (await wire.http.get(NOTES)).json()
    async with session_scope() as db:
        run = await db.get_one(cu.Run, active)
        assert run.state == "ended" and run.reason == "source_changed"
        assert not run.sealed and "reading_until" not in run.evidence
        assert not (await db.get_one(cu.Run, rid)).sealed


async def test_withdrawal_while_thinking_discards_the_late_interpretation(wire):
    aid, rid = await reading(wire)
    await deliver(rid)
    await private_step(wire, aid, {**CHOICE, "goal": "核对当前变化"})
    active = (await get(aid)).checkpoint["computer_pending"]["run_id"]

    async def discard():
        response = await wire.http.delete(f"{NOTES}/{rid}")
        assert response.is_success
        return {"thought": "已撤回的公告不应带回来"}

    router = wire.env.app.state.router
    router.choices = [WITH_THOUGHT, discard]
    await wire.send(notice(wire, await wire.watch()))
    await wire.recv("unwatch")
    assert len(router.requests) == 4 and not (await wire.http.get(NOTES)).json()
    async with session_scope() as db:
        run = await db.get_one(cu.Run, active)
        assert run.state == "ended" and not run.sealed
        assert not (await db.get_one(cu.Run, rid)).sealed
