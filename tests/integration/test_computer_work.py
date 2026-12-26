"""Real work attempts, controller authentication, PostgreSQL and a simulated paired field."""

import asyncio
import json
from datetime import timedelta

import pytest
from sqlalchemy import select

from ling.domains.desktop import computer_use as cu
from ling.infra.db import session_scope
from ling.infra.models import WorkAttempt, WorkRow, utcnow
from ling.kernel.work import calls, delivery
from tests.integration.test_computer_use import MATERIAL, ROOT, Scripted, operation
from tests.integration.test_computer_use import wire as wire
from tests.integration.test_tools_turn_wiring import endpoint as endpoint
from tests.integration.test_work import Model, advance, command, configure, get, post
from tests.integration.test_work_branches import decide
from tests.integration.test_work_terms import messages

JOB = "computer:grant_a"
REQ = dict(objective="整理渡口说明，填入指定编辑区", job=JOB, job_revision=1, require_job=True)


async def menu(wire):
    reply = await wire.http.get("/v1/work-sources")
    assert reply.status_code == 200
    return [field for field in reply.json() if field["ref"].startswith("computer:")]


async def link(wire, **fields):
    await configure(wire.env, background_tools=["computer"])
    await wire.grant(purposes=["work"])
    options = await menu(wire)
    assert len(options) == 1
    field = options[0]
    assert field["revision"] == 1 and field["name"] == "示例编辑区" and field["ref"] == JOB
    assert "stamp" not in field and "owner" not in field
    return (await post(wire.env, {**REQ, **fields}))["id"]


async def propose(wire, wid, *, own=False):
    e = wire.env
    await decide(e, "write", text=MATERIAL)
    ref = (await get(e, wid))["latest"]
    args = {"ref": ref}
    if own:
        args["scope_ref"] = "grant_a"
    view = await decide(e, "invoke", tool="computer.write", args=args)
    assert any(t["id"] == "computer.write" for t in view["可用工具"])
    detail = await get(e, wid)
    a = next(a for a in detail["attempts"] if a["state"] == "approval")
    proposal = a["tool_proposal"]
    assert proposal["kind"] == "computer" and proposal["destination"] == "示例编辑区"
    assert proposal["args"] == dict(text=MATERIAL, ref=ref, revision=1)
    assert not (await wire.status())["runs"]
    return a["id"], ref


async def queue(wire, wid, *, own=False):
    e = wire.env
    aid, ref = await propose(wire, wid, own=own)
    await command(e, wid, "approve_tool", target=aid)
    assert not (await wire.status())["runs"]
    await asyncio.gather(calls.dispatch(e.settings), calls.dispatch(e.settings))
    status = await wire.status()
    assert len(status["runs"]) == 1, await get(e, wid)
    run = status["runs"][0]
    assert run["source"] == "work" and run["state"] == "queued"
    assert MATERIAL not in str(status) and REQ["objective"] not in str(status)
    return run, aid, ref


async def collect(wire):
    future = utcnow() + timedelta(seconds=4)
    assert await calls.dispatch(wire.env.settings, clock=lambda: future)
    return future


async def finish(wire):
    issued = await wire.issue(await wire.prepare())
    await wire.send(wire.proof(issued))
    await wire.recv("unwatch")
    assert not wire.env.app.state.router.requests
    return issued


async def test_current_approved_field_write_is_independent_from_delivery(wire):
    e = wire.env
    win = (await wire.http.post("/v1/sessions", json={"title": "渡口稿件"})).json()["session_id"]
    wid = await link(wire, window_id=win, delivery="deliver")
    run, aid, ref = await queue(wire, wid)
    assert (await get(e, wid))["job_check"] == dict(kind="computer", required=True, passed=False)
    issued = await finish(wire)
    assert not (await get(e, wid))["job_check"]["passed"]
    future = await collect(wire)
    assert not await messages(win)
    detail = await get(e, wid)
    assert detail["job_check"]["passed"]
    call = next(a for a in detail["attempts"] if a["id"] == aid)
    assert call["receipt"]["operation"] == issued["op_id"]
    assert MATERIAL not in str(call)
    async with session_scope() as db:
        assert (await db.get(cu.Run, run["id"])).sealed == ""
        assert len(list(await db.scalars(select(cu.Step)))) == 1
    model = Model(dict(action="submit", ref=ref, note="渡口说明已核对"))
    assert await advance(e.settings, model, clock=lambda: future)
    assert model.inputs[0]["作业验收"]["passed"] and not await messages(win)
    assert await delivery.dispatch(e.settings, clock=lambda: future)
    assert await messages(win) == [MATERIAL]
    assert not await delivery.dispatch(e.settings, clock=lambda: future)


async def test_notepad_manual_and_expired_choices_do_not_grant_computer_access(wire):
    e = wire.env
    await wire.grant()
    await configure(e, background_tools=["desktop"])
    assert not await menu(wire)
    await post(e, REQ, code=409)
    await configure(e, background_tools=["computer"])
    assert not await menu(wire)
    await post(e, REQ, code=409)
    await wire.grant(purposes=["work"], expected_revision=1)
    assert (await menu(wire))[0]["revision"] == 2
    await post(e, REQ, code=409)
    for invalid in (None, True, 0):
        await post(e, dict(REQ, job_revision=invalid), code=422)
    await post(
        e,
        dict(REQ, job_revision=2, interval_days=2, due=(utcnow() + timedelta(hours=2)).isoformat()),
        code=409,
    )
    assert (await post(e, dict(REQ, job_revision=2)))["state"] == "ready"
    assert not (await wire.status())["runs"]


@pytest.mark.parametrize("point", ["review", "approved", "waiting", "ready"])
async def test_replacing_scope_invalidates_the_preview_and_the_issued_attempt(wire, point):
    e = wire.env
    wid = await link(wire)
    aid, _ = await propose(wire, wid)
    if point != "review":
        await command(e, wid, "approve_tool", target=aid)
    if point in {"waiting", "ready"}:
        assert await calls.dispatch(e.settings)
    if point == "ready":
        op = await wire.prepare()
    await wire.grant(expected_revision=1, purposes=["work"])
    if point == "review":
        data = await get(e, wid)
        assert not next(a for a in data["attempts"] if a["id"] == aid)["tool_proposal"]
        await post(
            e,
            dict(action="approve_tool", expected=data["version"], target=aid),
            path=f"/{wid}/commands",
            key="stale",
            code=409,
        )
    if point == "approved":
        assert await calls.dispatch(e.settings)
    if point == "ready":
        await wire.send({**operation(op), "type": "ready", "ready_id": "former"})
        await wire.recv("unwatch")
    if point in {"waiting", "ready"}:
        await collect(wire)
    assert not (await get(e, wid))["job_check"]["passed"]
    async with session_scope() as db:
        assert all(s.dispatch == "not_called" for s in await db.scalars(select(cu.Step)))
        assert all(r.state == "ended" and not r.sealed for r in await db.scalars(select(cu.Run)))


@pytest.mark.parametrize("action", ["revise", "withdraw", "stop_tool", "cancel", "pause", "forget"])
async def test_owner_control_before_ready_never_releases_old_material(wire, action):
    e = wire.env
    wid = await link(wire)
    run, aid, _ = await queue(wire, wid)
    op = await wire.prepare()
    extra = {"revise": dict(text="改写为第二稿"), "stop_tool": dict(target=aid)}
    await command(e, wid, action, **extra.get(action, {}))
    await wire.send({**operation(op), "type": "ready", "ready_id": "stale"})
    await wire.recv("unwatch")
    async with session_scope() as db:
        assert (await db.get(cu.Step, op["op_id"])).dispatch == "not_called"
        assert not (await db.get(cu.Run, run["id"])).sealed
        attempt = await db.get(WorkAttempt, aid)
        assert attempt.state == "cancelled"
        if action == "forget":
            assert not attempt.package
    assert MATERIAL not in str(await wire.status())


@pytest.mark.parametrize("case", ["new_draft", "before_submit", "before_send", "withdraw"])
async def test_recheck_current_operation_before_submit_and_delivery(wire, case):
    e = wire.env
    win = (await wire.http.post("/v1/sessions", json={"title": "验收"})).json()["session_id"]
    wid = await link(wire, window_id=win, delivery="deliver")
    _, _, ref = await queue(wire, wid)
    op = await finish(wire)
    future = await collect(wire)
    assert (await get(e, wid))["job_check"]["passed"]

    async def lose_proof():
        async with session_scope() as db:
            (await db.get(cu.Step, op["op_id"])).effect = "unknown"

    if case == "new_draft":
        assert await advance(
            e.settings, Model(dict(action="write", text="这版不同")), clock=lambda: future
        )
        ref = (await get(e, wid))["latest"]
    if case == "before_submit":
        await lose_proof()
    if case == "withdraw":
        await command(e, wid, "withdraw")
    model = Model(dict(action="submit", ref=ref, note="请按最新的版本提交"))
    assert await advance(e.settings, model, clock=lambda: future)
    assert model.inputs[0]["作业验收"]["passed"] is (case == "before_send")
    if case == "before_send":
        await lose_proof()
    # The dispatcher also claims and records requests it has to block.
    assert await delivery.dispatch(e.settings, clock=lambda: future) is (case == "before_send")
    if case == "before_send":
        assert (await get(e, wid))["delivery"]["state"] == "blocked"
    assert not await messages(win)


@pytest.mark.parametrize("case", ["unknown", "partial", "taken_over", "already"])
async def test_never_claim_another_persons_write_or_replay_uncertain_input(wire, case):
    e = wire.env
    wid = await link(wire)
    run, aid, _ = await queue(wire, wid)
    if case in {"taken_over", "already"}:
        if case == "taken_over":
            old = await wire.prepare()
            await wire.pulse(taken=True)
            await wire.recv("unwatch")
            await wire.pulse()
            await wire.until(lambda s: not s["taken"])
            assert (await wire.command(await wire.detail(run), "resume")).status_code == 200
        await wire.send(wire.observation(await wire.watch(), check_result="value_matches"))
        state = "already_satisfied"
    else:
        issued = await wire.issue(await wire.prepare())
        await wire.send({**operation(issued), "type": "receipt", "dispatch": case, "effect": case})
        state = "unknown"
    await wire.recv("unwatch")
    future = await collect(wire)
    data = await get(e, wid)
    assert data["state"] == "review" and not data["job_check"]["passed"]
    attempt = next(a for a in data["attempts"] if a["id"] == aid)
    assert attempt["state"] == state
    assert not await advance(e.settings, Model(), clock=lambda: future)
    assert not await calls.dispatch(e.settings, clock=lambda: future)
    async with session_scope() as db:
        steps = list(await db.scalars(select(cu.Step)))
        assert len(steps) <= 1
        if case == "taken_over":
            assert steps[0].id == old["op_id"] and steps[0].dispatch == "not_called"


@pytest.mark.parametrize("purpose", ["work", "life"])
async def test_personal_work_only_offers_self_use_without_borrowing_a_private_commission(
    wire, purpose
):
    from tests.integration.test_work_life_choice import create_self

    e = wire.env
    await configure(e, background_tools=["computer"])
    wid = await create_self(e, utcnow() - timedelta(days=2), "自用的渡口稿")
    await wire.grant(purposes=[purpose])
    if purpose == "work":
        await decide(e, "write", text=MATERIAL)
        view = await decide(e, "read", ref=(await get(e, wid))["latest"])
        assert "computer.write" not in str(view["可用工具"])
        assert not (await wire.status())["runs"]
        return
    assert not await menu(wire)
    run, aid, _ = await queue(wire, wid, own=True)
    await finish(wire)
    await collect(wire)
    async with session_scope() as db:
        w = await db.get(WorkRow, wid)
        assert not w.window_id and not w.subject_id and w.source["kind"] == "life"
        task = await db.get(cu.Run, run["id"])
        assert not task.binding["window_id"] and task.binding["kind"] == "life"
        assert (await db.get(WorkAttempt, aid)).state == "succeeded"


async def test_a_chat_proposal_needs_explicit_owner_selection_and_new_revision(wire, endpoint):
    from tests.integration.test_tools_turn_wiring import _bind_model
    from tests.integration.test_work_chat_terms import call, open_window, spec, turn

    e = wire.env
    await _bind_model(e, enabled=True, kind="local")
    await configure(e, background_tools=["computer"])
    win = await open_window(e)
    (reply,) = await turn(e, endpoint, win, "帮我整理一份渡口说明", call(0, "start"))
    assert "computer" not in str(spec(endpoint))
    wid = json.loads(reply["data"])["id"]
    e.app.state.router = Scripted()
    await wire.grant(purposes=["work"])
    await decide(e, "write", text="未授权的一稿")
    item = await get(e, wid)
    assert item["source"] == "chat" and not item.get("job_check")
    view = await decide(e, "read", ref=item["latest"])
    assert "computer.write" not in str(view["可用工具"])
    choice = dict(grant_id="grant_a", revision=1)
    await post(
        e,
        dict(action="pause", expected=item["version"], computer=choice),
        path=f"/{wid}/commands",
        key="no",
        code=409,
    )
    await command(
        e, wid, "revise", text="新一稿请写入选定编辑区", computer=choice, require_job=True
    )
    changed = await get(e, wid)
    assert changed["revision"] == item["revision"] + 1 and not changed["latest"]
    assert changed["job_check"] == dict(kind="computer", required=True, passed=False)
    await queue(wire, wid)
    await finish(wire)
    await collect(wire)
    assert (await get(e, wid))["job_check"]["passed"]


@pytest.mark.parametrize("scope", ["same", "other", "global"])
async def test_emergency_stop_cleared_before_ready_never_resurrects_old_permission(wire, scope):
    from tests.integration.test_work_chat_terms import open_window

    e = wire.env
    win, other = await open_window(e), await open_window(e)
    wid = await link(wire, window_id=win)
    run, _, _ = await queue(wire, wid)
    op = await wire.prepare()
    path = "/v1/tools/emergency-stop"
    target = {"scope": {"same": win, "other": other, "global": "global"}[scope]}
    assert (await wire.http.put(path, json=target)).status_code == 200
    assert (await wire.http.delete(path, params=target)).status_code == 200
    if scope == "other":
        permit = await wire.issue(op)
        await wire.send(wire.proof(permit))
    else:
        await wire.send({**operation(op), "type": "ready", "ready_id": "late"})
    await wire.recv("unwatch")
    await collect(wire)
    assert (await get(e, wid))["job_check"]["passed"] is (scope == "other")
    if scope != "other":
        assert (await wire.detail(run))["reason"] == "emergency_stop"


@pytest.mark.parametrize("witness", [False, True])
async def test_queued_attempt_after_reconnect_reads_only_the_original_local_operation(
    wire, witness
):
    from ling.domains.desktop.service import lock_device

    wid = await link(wire)
    run, _, _ = await queue(wire, wid)
    issued = await wire.issue(await wire.prepare())
    await wire.close()
    async with session_scope() as db:
        device = await lock_device(db, wire.env.settings.actor_id)
        device.computer_input = {**device.computer_input, "until": utcnow().timestamp() - 1}
    await wire.connect()
    query = await wire.recv("status")
    assert query["op_id"] == issued["op_id"] and query["run_id"] == run["id"]
    await wire.send({**query, "receipt": wire.proof(issued) if witness else None})
    await wire.recv("ack")
    await collect(wire)
    assert (await get(wire.env, wid))["job_check"]["passed"] is witness
    async with session_scope() as db:
        assert (await db.scalars(select(cu.Step))).one().id == issued["op_id"]
    assert (await wire.http.delete(ROOT + "/grants/grant_a")).status_code == 204
    assert not (await get(wire.env, wid))["job_check"]["passed"]


@pytest.mark.parametrize("on_return", ["unchanged", "changed", "changed_again"])
async def test_approved_draft_cannot_replace_a_human_edit_on_resume(wire, on_return):
    wid = await link(wire)
    run, _, _ = await queue(wire, wid)
    old = await wire.prepare()
    await wire.pulse(taken=True)
    await wire.recv("unwatch")
    await wire.pulse()
    await wire.until(lambda s: not s["taken"])
    assert (await wire.command(await wire.detail(run), "resume")).is_success

    stamp = "state_a" if on_return == "unchanged" else "human_edit"
    await wire.send(wire.observation(await wire.watch(), state=stamp))
    if on_return != "unchanged":
        await wire.recv("unwatch")
        waiting = await wire.detail(run)
        assert waiting["state"] == "waiting" and waiting["seq"] == 1
        decision = waiting["decision"]
        assert decision["kind"] == "input" and "替换" in decision["detail"]
        assert decision["text"] is None and MATERIAL not in str(waiting)
        assert (await wire.command(waiting, "approve", decision_id=decision["id"])).is_success
        if on_return == "changed_again":
            await wire.send(wire.observation(await wire.watch(), state="later_human_edit"))
            await wire.recv("unwatch")
            paused = await wire.detail(run)
            assert paused["reason"] == "target_changed" and paused["seq"] == 1
            assert not (await get(wire.env, wid))["job_check"]["passed"]
            return
        await wire.send(wire.observation(await wire.watch(), state=stamp))
    issued = await wire.issue(await wire.recv("prepare"))
    assert issued["op_id"] != old["op_id"]
    await wire.send(wire.proof(issued))
    await wire.recv("unwatch")
    await collect(wire)
    assert (await get(wire.env, wid))["job_check"]["passed"]
    async with session_scope() as db:
        assert (await db.get(cu.Step, old["op_id"])).effect == "not_called"
        assert (await db.get(cu.Step, issued["op_id"])).effect == "verified"
