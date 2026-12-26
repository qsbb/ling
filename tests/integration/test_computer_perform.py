"""A local commission may have no manuscript. Exercise the actual work and device boundaries."""

import asyncio

import pytest
from sqlalchemy import select

from ling.contracts import computer_use as c
from ling.domains.desktop import computer_use as cu
from ling.domains.work import jobs, service
from ling.infra.db import session_scope
from ling.infra.models import Message, WorkEvent, WorkRow
from ling.kernel.work import calls, delivery
from tests.integration.test_computer_artifacts import SAVE, TARGET, observe, review
from tests.integration.test_computer_artifacts import export as export
from tests.integration.test_computer_use import ROOT, operation
from tests.integration.test_computer_use import wire as wire
from tests.integration.test_computer_work import JOB, collect, menu
from tests.integration.test_work import Model, advance, command, configure, get, post
from tests.integration.test_work_branches import decide

TASK = "请看地图，把西岸标出来，在原处保留原图。"
GOAL = "在本机工作副本标记西岸，导出到本人指定位置。"
PRIVATE = "委托人的补充和备注只在事项页里"
TOOL = "computer.perform"


async def commission(wire, revision=1, *, mode="operate", **kwargs):
    e = wire.env
    await configure(e, background_tools=["computer"])
    await wire.grant(mode=mode, purposes=["work"], expected_revision=revision - 1)
    fields = await menu(wire)
    assert len(fields) == 1 and fields[0]["ref"] == JOB
    check = "artifact" if wire.scope.get("artifact") and mode == "operate" else "review"
    assert fields[0]["check"] == check and fields[0]["mode"] == mode
    assert fields[0].get("format") == wire.scope.get("artifact")
    body = dict(
        objective=TASK, requirements=PRIVATE, job=JOB, job_revision=revision, require_job=True
    )
    return (await post(e, {**body, **kwargs}))["id"]


async def propose(wire, wid, goal=GOAL):
    view = await decide(wire.env, "invoke", tool=TOOL, args={"goal": goal})
    assert view["已读回的最新稿"] is None
    assert TOOL in str(view["可用工具"]) and "computer.write" not in str(view["可用工具"])
    item = await get(wire.env, wid)
    a = next(t for t in item["attempts"] if t["state"] == "approval")
    p = a["tool_proposal"]
    assert p and p["kind"] == "computer" and p["destination"] == wire.scope["label"]
    assert p["args"]["goal"] == goal and p["args"]["action_model"]
    assert p["args"]["check"] == item["computer_field"]["check"]
    assert PRIVATE not in str(p)
    assert not (await wire.status())["runs"]
    return a["id"]


async def enqueue(wire, wid):
    aid = await propose(wire, wid)
    await command(wire.env, wid, "approve_tool", target=aid)
    await asyncio.gather(calls.dispatch(wire.env.settings), calls.dispatch(wire.env.settings))
    status = await wire.status()
    assert len(status["runs"]) == 1, await get(wire.env, wid)
    run = status["runs"][0]
    assert run["state"] == "queued" and run["source"] == "work"
    assert TASK not in str(status) and PRIVATE not in str(status) and GOAL not in str(status)
    return run, aid


async def input_once(wire, witness, *, uncertain=False):
    await observe(wire, witness)
    action = await wire.recv("prepare")
    assert action["action"] == SAVE
    issued = await wire.issue(action)
    await wire.send(
        {
            **operation(issued),
            "type": "receipt",
            "dispatch": "unknown" if uncertain else "returned",
            "effect": "unknown" if uncertain else "observed",
            "proof": "" if uncertain else "scene_changed",
        }
    )
    await wire.recv("unwatch")
    return issued


async def settle_output(wire, witness, output, run):
    output.write_text('{"岸别":"西"}', encoding="utf-8")
    await review(wire, witness, run)
    await observe(wire, witness)
    await wire.recv("unwatch")
    assert (await wire.detail(run))["artifact"]["review"] == "accepted"
    return await collect(wire)


@pytest.mark.parametrize("export", [None, "project"], indirect=True)
async def test_perform_two_steps_verified_locally_without_a_text_artifact(export):
    wire, witness, original, output = export
    e = wire.env
    wid = await commission(wire, 2)
    run, aid = await enqueue(wire, wid)
    e.app.state.router.choices = [SAVE, SAVE]
    assert run["check"] == "artifact"
    for seq in (1, 2):
        await input_once(wire, witness)
        item = await wire.detail(run)
        assert item["seq"] == seq and not item["outcome"]
        assert not (await get(e, wid))["job_check"]["passed"]
    assert len(e.app.state.router.requests) == 2
    for request in e.app.state.router.requests:
        assert GOAL in str(request["messages"])
        assert TASK not in str(request["messages"]) and PRIVATE not in str(request["messages"])
    future = await settle_output(wire, witness, output, run)
    detail = await get(e, wid)
    assert detail["job_check"]["passed"] and not detail["latest"]
    a = next(a for a in detail["attempts"] if a["id"] == aid)
    assert a["state"] == "succeeded" and a["receipt"]["refs"] == []
    assert a["receipt"]["verified"] and a["receipt"]["operation"]
    assert a["receipt"]["version"] == 1 and a["receipt"]["check"] == "artifact"
    if "project" in wire.scope:
        assert a["receipt"]["local_version"] == 2
    else:
        assert "local_version" not in a["receipt"]
    model = Model(dict(action="submit", note="指定导出已由本人验收"))
    assert await advance(e.settings, model, clock=lambda: future)
    item = await get(e, wid)
    assert model.inputs[0]["作业验收"]["passed"]
    assert TOOL not in {t["id"] for t in model.inputs[0]["可用工具"]}
    assert item["state"] == "completed" and item["delivery"]["state"] == "none"
    assert not await delivery.dispatch(e.settings, clock=lambda: future)
    assert not item["latest"] and not item.get("verified")
    async with session_scope() as db:
        w = await db.get_one(WorkRow, wid)
        assert not await db.scalar(select(WorkEvent.seq).where(WorkEvent.kind == "artifact"))
        assert not await db.scalar(select(Message.id))
        assert await service.results_current(db, w)
        row = await db.get_one(cu.Run, run["id"])
        assert not row.sealed
        assert row.evidence["acceptance"] == a["receipt"]["operation"]
        assert original.name not in str(item) and output.name not in str(item)
        if "project" in wire.scope:
            verified = row.evidence
            row.evidence = {k: v for k, v in verified.items() if k != "saved"}
            await db.flush()
            assert not await jobs.proof(db, w, None)
            row.evidence = {**verified, "saved": {**verified["saved"], "project_ref": "other"}}
            await db.flush()
            assert not await jobs.proof(db, w, None)
            row.evidence = verified
        row.evidence = {**row.evidence, "accepted_version": "different"}
        await db.flush()
        assert not await jobs.proof(db, w, None)
        assert not await service.results_current(db, w)


async def window(wire):
    await wire.close()
    wire.scope = dict(scope_ref="map", label="路线图", kind="window", actions=["invoke"])
    await wire.connect()
    wire.http.headers["Accept"] = c.V2_MEDIA


@pytest.mark.parametrize("mode", ["read", "operate"])
async def test_read_or_examine_existing_result_needs_actual_review(wire, mode):
    await window(wire)
    e = wire.env
    wid = await commission(wire, mode=mode)
    run, aid = await enqueue(wire, wid)
    assert run["check"] == "review"
    e.app.state.router.choices = [{"kind": "finish"}]
    watch = await wire.watch()
    assert watch["mode"] == mode
    target = {**TARGET, "actions": []} if mode == "read" else TARGET
    await wire.send(wire.observation(watch, targets=[target]))
    await wire.recv("unwatch")
    task = await wire.detail(run)
    assert task["decision"]["kind"] == "review"
    assert not (await get(e, wid))["job_check"]["passed"]
    assert (await wire.command(task, "approve", decision_id=task["decision"]["id"])).is_success
    future = await collect(wire)
    a = next(a for a in (await get(e, wid))["attempts"] if a["id"] == aid)
    assert a["receipt"]["operation"] == task["decision"]["id"]
    assert "version" not in a["receipt"]
    assert await advance(
        e.settings, Model(dict(action="submit", note="本人认可了现场")), clock=lambda: future
    )
    assert (await get(e, wid))["state"] == "completed"


@pytest.mark.parametrize("when", ["approval", "queued", "review", "unknown", "version"])
async def test_wrong_work_or_unresolved_attempt_never_proves_the_new_result(export, when):
    wire, witness, _, output = export
    e = wire.env
    wid = await commission(wire, 2)
    if when == "approval":
        aid = await propose(wire, wid)
        await wire.grant(mode="operate", purposes=["work"], expected_revision=2)
        item = await get(e, wid)
        a = next(a for a in item["attempts"] if a["id"] == aid)
        assert not a.get("tool_proposal")
        assert not (await wire.status())["runs"]
    else:
        run, aid = await enqueue(wire, wid)
        if when == "queued":
            await command(e, wid, "revise", text="只核对东岸")
            assert (await wire.detail(run))["state"] == "ended"
        else:
            await input_once(wire, witness, uncertain=when == "unknown")
            if when == "unknown":
                due = await settle_output(wire, witness, output, run)
                a = next(a for a in (await get(e, wid))["attempts"] if a["id"] == aid)
                assert a["state"] == "unknown"
                await command(e, wid, "revise", text="还是在这张图上标注西岸", require_job=True)
                repeat = Model(dict(action="invoke", tool=TOOL, args={"goal": GOAL}))
                assert await advance(e.settings, repeat, clock=lambda: due)
                assert TOOL not in {t["id"] for t in repeat.inputs[0]["可用工具"]}
                assert len((await wire.status())["runs"]) == 1
            else:
                output.write_text('{"渡口":"东"}')
                await review(wire, witness, run)
                if when == "review":
                    await command(e, wid, "withdraw")
                else:
                    output.write_text('{"渡口":"西"}')
                    await observe(wire, witness)
                    await wire.recv("unwatch")
                    item = await wire.detail(run)
                    assert item["artifact"]["version"] == 2 and item["state"] == "waiting"
    assert not (await get(e, wid))["job_check"]["passed"]
    assert not await delivery.dispatch(e.settings)


async def test_no_implicit_goal_from_a_chat_or_legacy_grant(wire):
    await window(wire)
    wire.http.headers["Accept"] = "application/json"
    status = await wire.status()
    r = await wire.http.put(
        ROOT + "/grants/grant_a",
        json=dict(
            expected_revision=0,
            scope_ref="map",
            mode="operate",
            purposes=["work"],
            action_model=status["action_model"]["key"],
        ),
    )
    assert not r.is_success
    assert not (await wire.status())["grants"]
    wire.http.headers["Accept"] = c.V2_MEDIA
    await configure(wire.env, background_tools=["computer"])
    await wire.grant(mode="operate", purposes=["life", "manual"])
    assert not await menu(wire)
    await post(wire.env, dict(objective=TASK, job=JOB, job_revision=1), code=409)


@pytest.mark.parametrize("extra", ["check", "delivery"])
async def test_computer_review_does_not_satisfy_a_text_obligation(export, extra):
    wire, witness, _, output = export
    e = wire.env
    if extra == "check":
        args = {"checks": [{"text": "岸别"}]}
    else:
        win = (await e.client.post("/v1/sessions", json={"title": "原会话"})).json()["session_id"]
        args = {"window_id": win, "delivery": "deliver"}
    wid = await commission(wire, 2, **args)
    run, _ = await enqueue(wire, wid)
    await input_once(wire, witness)
    future = await settle_output(wire, witness, output, run)
    assert await advance(
        e.settings, Model(dict(action="submit", note="仅确认本机操作")), clock=lambda: future
    )
    assert (await get(e, wid))["state"] != "completed"
    assert not await delivery.dispatch(e.settings, clock=lambda: future)
    async with session_scope() as db:
        assert not await db.scalar(select(Message.id))


async def test_input_preview_only_on_focused_approved_commission_and_clean_after_withdrawal(wire):
    await window(wire)
    e = wire.env
    await wire.close()
    wire.scope = dict(scope_ref="map", label="路线图", kind="window", actions=["set_value"])
    await wire.connect()
    await configure(e, background_tools=["computer"])
    await wire.grant(mode="operate", purposes=["work"], confirm_input=True)
    wid = (await post(e, dict(objective=TASK, job=JOB, job_revision=1)))["id"]
    run, _ = await enqueue(wire, wid)
    actual = "新标注内容，不是委托本身"
    e.app.state.router.choices = [{"kind": "set_value", "target_ref": "field_a", "text": actual}]
    await wire.send(wire.observation(await wire.watch()))
    await wire.recv("unwatch")
    generic = await wire.status()
    assert actual not in str(generic) and GOAL not in str(generic)
    assert not generic["runs"][0]["decision"]
    url = ROOT + "?focus=" + run["id"]
    pending = (await wire.http.get(url)).json()["runs"][0]
    assert pending["goal"] == GOAL and pending["decision"]["text"] == actual
    assert "示例说明" in pending["decision"]["target"]
    assert PRIVATE not in str(pending)
    wire.http.headers["Accept"] = "application/json"
    legacy = await wire.detail(run)
    assert actual not in str(legacy) and GOAL not in str(legacy) and not legacy["decision"]
    assert not (
        await wire.command(pending, "approve", decision_id=pending["decision"]["id"])
    ).is_success
    wire.http.headers["Accept"] = c.V2_MEDIA
    await command(e, wid, "withdraw")
    assert not (
        await wire.command(pending, "approve", decision_id=pending["decision"]["id"])
    ).is_success
    assert actual not in str((await wire.http.get(url)).json())
    async with session_scope() as db:
        row = await db.get_one(cu.Run, run["id"])
        assert row.state == "ended" and not row.sealed and not row.decision


async def test_unapproved_work_or_different_revision_cannot_claim_accepted_result(export):
    wire, witness, _, output = export
    e = wire.env
    wid = await commission(wire, 2)
    await decide(e, "submit", note="还未开始")
    assert (await get(e, wid))["state"] != "completed"
    run, aid = await enqueue(wire, wid)
    await input_once(wire, witness)
    await settle_output(wire, witness, output, run)
    async with session_scope() as db:
        from ling.infra.models import WorkAttempt

        w = await db.get_one(WorkRow, wid)
        call = await db.get_one(WorkAttempt, aid)
        assert await jobs.proof(db, w, None)
        original = dict(call.package)
        for changes in (
            {"approved": "wrong"},
            {"args": {"goal": "改为东岸"}},
            {"tool": "computer.write"},
        ):
            call.package = {**original, **changes}
            await db.flush()
            assert not await jobs.proof(db, w, None)
        call.package = original
        await db.flush()
    await command(e, wid, "revise", text="改为东岸")
    detail = await get(e, wid)
    assert not detail["job_check"]["passed"]
    assert not await delivery.dispatch(e.settings)


async def finish_read(wire, run):
    wire.env.app.state.router.choices = [{"kind": "finish"}]
    watch = await wire.watch()
    await wire.send(wire.observation(watch, targets=[{**TARGET, "actions": []}]))
    await wire.recv("unwatch")
    task = await wire.detail(run)
    assert task["decision"]["kind"] == "review"
    decision = task["decision"]["id"]
    assert (await wire.command(task, "approve", decision_id=decision)).is_success
    return await collect(wire), decision


@pytest.mark.parametrize("second", ["decline", "stop", "finish", "lost"])
async def test_only_the_approved_computer_attempt_can_settle_the_current_result(wire, second):
    await window(wire)
    e = wire.env
    wid = await commission(wire, mode="read")
    one, first = await enqueue(wire, wid)
    due, initial_review = await finish_read(wire, one)
    assert (await get(e, wid))["job_check"]["passed"]
    await command(e, wid, "revise", text="再看东岸是否已更新", require_job=True)
    again = Model(dict(action="invoke", tool=TOOL, args={"goal": "再看东岸是否已更新"}))
    assert await advance(e.settings, again, clock=lambda: due)
    item = await get(e, wid)
    assert not item["job_check"]["passed"]
    assert TOOL in str(again.inputs[0]["可用工具"])
    current = next(a["id"] for a in item["attempts"] if a["state"] == "approval")
    assert current != first
    proposal = next(a["tool_proposal"] for a in item["attempts"] if a["id"] == current)
    assert proposal["rewrite"] and proposal["args"]["goal"] == "再看东岸是否已更新"
    await post(
        e,
        dict(action="approve_tool", expected=item["version"], target=current),
        key="wrong-choice",
        path=f"/{wid}/commands",
        code=409,
    )
    if second != "decline":
        await command(e, wid, "approve_rewrite", target=current)
    if second in {"decline", "stop"}:
        await command(e, wid, "stop_tool", target=current)
        assert not (await get(e, wid))["job_check"]["passed"]
        assert len((await wire.status())["runs"]) == 1
        return
    assert await calls.dispatch(e.settings)
    two = next(r for r in (await wire.status())["runs"] if r["state"] == "queued")
    due, reviewed = await finish_read(wire, two)
    assert reviewed != initial_review
    async with session_scope() as db:
        w = await db.get_one(WorkRow, wid)
        if second == "lost":
            row = await db.get_one(cu.Run, two["id"])
            row.evidence = {**row.evidence, "acceptance": "unavailable"}
            await db.flush()
            assert not await jobs.proof(db, w, None)
            return
        proof = await jobs.proof(db, w, None)
        assert proof and proof["ref"] == current and proof["operation"] == reviewed
    assert await advance(
        e.settings, Model(dict(action="submit", note="已核对最新结果")), clock=lambda: due
    )
    async with session_scope() as db:
        row = await db.get_one(WorkRow, wid)
        assert row.state == "completed" and row.progress["computer_result"] == proof
