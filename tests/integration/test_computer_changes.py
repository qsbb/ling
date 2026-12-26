"""Correcting a live task never changes the identity of an existing operation."""

import json
from uuid import uuid4

import pytest

from ling.contracts.computer_use import V2_MEDIA
from ling.domains.desktop import computer_use as cu
from ling.infra.db import session_scope
from tests.integration.test_computer_use import EDIT, GOAL, ROOT, operation
from tests.integration.test_computer_use import wire as wire

NEW_GOAL = "换成西岸，不动原稿"
NEW_TEXT = "西岸渡口 · 第四稿"


def change(run, **changes):
    return dict(
        command_id=str(uuid4()),
        expected_revision=run["revision"],
        expected_goal_rev=run["goal_rev"],
        **changes,
    )


async def post(wire, run, body):
    path = "answers" if "answer" in body else "revisions"
    return await wire.http.post(f"{ROOT}/runs/{run['id']}/{path}", json=body)


async def revise(wire, run):
    payload = change(run, goal=NEW_GOAL, value=NEW_TEXT)
    r = await post(wire, run, payload)
    assert r.status_code == 200, r.text
    item = r.json()
    assert item["goal_rev"] == 2 and item["goal"] == NEW_GOAL
    assert (await post(wire, run, payload)).json() == item
    assert (await post(wire, run, {**payload, "goal": "改成别的内容"})).status_code == 409
    return item


async def test_revision_retires_unissued_preparation_and_does_not_send_old_text(wire):
    await wire.grant()
    run = await wire.start()
    prepared = await wire.prepare()
    updated = await revise(wire, await wire.detail(run))
    assert updated["state"] == "queued"
    assert updated["previous_action"]["dispatch"] == "not_called"
    await wire.send({**operation(prepared), "type": "ready", "ready_id": "late"})
    assert (await wire.recv("unwatch"))["run_revision"] == prepared["run_revision"]
    w = await wire.watch()
    assert w["value"] == NEW_TEXT
    wire.env.app.state.router.choices = [EDIT]
    await wire.send(wire.observation(w))
    second = await wire.recv("prepare")
    assert second["seq"] == 2 and second["op_id"] != prepared["op_id"]
    prompt = wire.env.app.state.router.requests[-1]["messages"][-1].content
    assert NEW_GOAL in prompt and GOAL not in prompt and NEW_TEXT not in prompt
    permit = await wire.issue(second)
    await wire.send(wire.proof(permit))
    await wire.recv("unwatch")
    assert (await wire.detail(run))["outcome"] == "achieved"


@pytest.mark.parametrize("later", ["normal", "pause", "stop", "unknown", "twice"])
async def test_inflight_correction_keeps_original_receipt_and_control(wire, later):
    await wire.grant()
    run = await wire.start()
    permit = await wire.issue(await wire.prepare())
    updated = await revise(wire, await wire.detail(run))
    assert updated["state"] == "waiting" and updated["reason"] == "prior_effect"
    assert updated["previous_action"]["pending"]
    if later in ("pause", "stop"):
        assert (await wire.command(updated, later)).status_code == 200
    if later == "twice":
        changed = await post(wire, run, change(updated, goal="再做一处修改"))
        assert changed.json()["goal_rev"] == 3
    proof = wire.proof(permit)
    if later == "unknown":
        proof.update(dispatch="unknown", effect="unknown", proof="")
    await wire.send(proof)
    await wire.recv("unwatch")
    item = await wire.detail(run)
    assert item["previous_action"] == dict(
        action="set_value",
        seq=1,
        goal_rev=1,
        pending=False,
        dispatch=proof["dispatch"],
        effect=proof["effect"],
    )
    assert item["outcome"] != "achieved"
    if later in ("pause", "stop"):
        assert item["state"] == {"pause": "paused", "stop": "ended"}[later]
        return
    assert item["state"] == "queued"
    assert "内容一致" not in item["summary"]
    w = await wire.watch()
    assert w["value"] == NEW_TEXT
    if later == "unknown":
        await wire.send(wire.observation(w))
        await wire.recv("unwatch")
        assert (await wire.detail(run))["decision"]["kind"] == "uncertain"


async def test_old_approval_loses_authority_on_revision_and_pause_is_sticky(wire):
    await wire.grant(confirm_input=True)
    run = await wire.start()
    w = await wire.watch()
    await wire.send(wire.observation(w))
    await wire.recv("unwatch")
    old = await wire.detail(run)
    corrected = await revise(wire, old)
    assert corrected["decision"] is None
    assert (
        await wire.command(old, "approve", decision_id=old["decision"]["id"])
    ).status_code == 409
    paused = (await wire.command(old, "pause")).json()
    r = await post(wire, run, change(paused, goal="暂时别填"))
    assert r.json()["state"] == "paused"
    assert (await post(wire, run, change(corrected, goal=NEW_GOAL))).status_code == 409
    assert (await wire.command(r.json(), "resume")).status_code == 200
    w = await wire.watch()
    assert w["value"] == NEW_TEXT
    wire.env.app.state.router.choices = [EDIT]
    await wire.send(wire.observation(w))
    await wire.recv("unwatch")
    assert (await wire.detail(run))["decision"]["text"] == NEW_TEXT


async def test_question_is_not_a_permit_answers_are_scoped_and_removed_on_revision(wire):
    wire.env.app.state.router.choices = [{"kind": "ask", "question": "请问用哪一侧的图例？"}, EDIT]
    await wire.grant()
    run = await wire.start()
    await wire.send(wire.observation(await wire.watch()))
    await wire.recv("unwatch")
    assert (await wire.detail(run))["decision"] is None
    wire.http.headers["Accept"] = V2_MEDIA
    pending = await wire.detail(run)
    preview = pending["decision"]
    assert preview["kind"] == "question" and "图例" in preview["detail"]
    assert (await wire.command(pending, "approve", decision_id=preview["id"])).status_code == 409
    reply = change(pending, decision_id=preview["id"], answer="我说的是西侧图例")
    assert (await post(wire, run, {**reply, "decision_id": "elsewhere"})).status_code == 409
    result = await post(wire, run, reply)
    assert result.status_code == 200 and result.json()["goal_rev"] == 1
    assert (await post(wire, run, reply)).json() == result.json()
    assert (await post(wire, run, {**reply, "command_id": str(uuid4())})).status_code == 409
    await wire.prepare()
    assert reply["answer"] in wire.env.app.state.router.requests[-1]["messages"][-1].content
    async with session_scope() as db:
        row = await db.get(cu.Run, run["id"])
        assert reply["answer"] not in str(row.__dict__)
    await revise(wire, await wire.detail(run))
    async with session_scope() as db:
        row = await db.get(cu.Run, run["id"])
        assert "answers" not in cu.unseal(wire.env.app.state.secret_box, row)
    await wire.http.delete(ROOT + "/grants/grant_a")
    body = json.dumps(await wire.detail(run), ensure_ascii=False)
    assert NEW_GOAL not in body and reply["answer"] not in body and NEW_TEXT not in body


@pytest.mark.parametrize("situation", ["taken", "offline", "revoked"])
async def test_revise_during_takeover_does_not_resume_or_bypass_current_authority(wire, situation):
    await wire.grant()
    run = await wire.start()
    await wire.pulse(taken=True)
    await wire.until(lambda status: status["taken"])
    if situation == "offline":
        await wire.close()
    elif situation == "revoked":
        assert (await wire.http.delete(ROOT + "/grants/grant_a")).is_success
    paused = await wire.detail(run)
    update = change(paused, goal=NEW_GOAL, value=NEW_TEXT)
    response = await post(wire, run, update)
    if situation != "taken":
        assert response.status_code == 409
        assert (await wire.detail(run))["goal_rev"] == 1
        return
    assert response.is_success
    current = response.json()
    assert current["goal"] == NEW_GOAL and current["state"] == "paused"
    assert (await wire.command(current, "resume")).status_code == 409
    await wire.pulse()
    await wire.until(lambda status: not status["taken"])
    assert (await wire.detail(run))["state"] == "paused"
    assert (await wire.command(current, "resume")).is_success
    assert (await wire.watch())["value"] == NEW_TEXT


@pytest.mark.parametrize(
    ("key", "handover", "approve"),
    [
        ("Ctrl+Z", True, True),
        ("Ctrl+Y", True, False),
        ("Ctrl+Z", False, None),
        ("Ctrl+S", True, None),
    ],
)
async def test_only_undo_or_redo_after_intervention_requires_a_fresh_confirmation(
    wire, key, handover, approve
):
    await wire.close()
    wire.scope = dict(scope_ref="editor", label="草稿", kind="window", actions=["key"])
    await wire.connect()
    await wire.grant(mode="operate", confirm_input=False)
    run = await wire.start(check="review", value=None)
    action = dict(kind="key", target_ref="editor", key=key)
    wire.env.app.state.router.choices = [action]
    target = dict(
        target_ref="editor",
        state_ref="current",
        role="Edit",
        name="说明",
        focused=True,
        actions=["key"],
    )
    if handover:
        await wire.watch()
        await wire.pulse(taken=True)
        await wire.recv("unwatch")
        await wire.pulse(taken=False)
        await wire.until(lambda s: not s["taken"])
        assert (await wire.command(await wire.detail(run), "resume")).is_success
    await wire.send(wire.observation(await wire.watch(), targets=[target]))
    if approve is not None:
        await wire.recv("unwatch")
        decision = await wire.detail(run)
        assert decision["seq"] == 0 and decision["decision"]["kind"] == "input"
        assert key in decision["decision"]["detail"] and "接手" in decision["decision"]["detail"]
        result = await wire.command(
            decision, "approve" if approve else "reject", decision_id=decision["decision"]["id"]
        )
        assert result.is_success
        if not approve:
            assert result.json()["state"] == "ended" and result.json()["seq"] == 0
            return
        await wire.send(wire.observation(await wire.watch(), targets=[target]))
    assert (await wire.recv("prepare"))["action"] == action
