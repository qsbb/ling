"""Read back the step's original event, before relying on the result or its derivatives."""

import pytest

from ling.domains.work.service import digest
from ling.infra.db import session_scope
from ling.infra.models import ActivityRow, WorkEvent, WorkRow, utcnow
from ling.kernel.work import children, delivery
from tests.integration.test_work import Model, command, configure, get
from tests.integration.test_work_branches import decide
from tests.integration.test_work_terms import create, messages, submit


def results(detail):
    return {x["name"]: (x["state"], x.get("ref")) for x in detail["step_results"]}


async def test_step_projection_separates_dependency_status_report_and_actual_draft(logged_in):
    e = logged_in
    await configure(e, internal=True)
    _, wid = await create(e, "none")
    assert not (await get(e, wid))["plan"]
    nodes = [
        dict(name="opening", task="开场"),
        dict(name="tree", task="树名", requires=["opening"]),
        dict(name="spot", task="位置", required=False),
        dict(name="ending", task="结尾", requires=["opening"], any_of=["tree", "spot"]),
        dict(name="essay", task="附录", optional=["ending"], required=False),
    ]
    await decide(e, "plan", steps=nodes)
    initial = await get(e, wid)
    assert results(initial) == {
        "opening": ("ready", None),
        "tree": ("waiting", None),
        "spot": ("ready", None),
        "ending": ("waiting", None),
        "essay": ("ready", None),
    }
    await decide(e, "write", step="opening", text="小树边是一条小路。")
    current = await get(e, wid)
    ref = current["latest"]
    assert results(current)["opening"] == ("draft", ref)
    assert results(current)["tree"] == ("ready", None)
    await decide(e, "delegate", step="tree", text="核对树种", ref=ref, runner="internal")
    job = next(row for row in (await get(e, wid))["attempts"] if row["runner"] == "internal")
    assert job["step"] == "tree" and job["input_ref"] == ref and job["task"] == "核对树种"
    assert "小树边" not in str(job)
    await children.advance(e.settings, Model(dict(action="return", text="猜是梧桐")))
    await decide(e, "follow_up", target=job["id"], text="哪一行？")
    await children.advance(e.settings, Model(dict(action="return", text="没有提到树种")))
    pending = await get(e, wid)
    row = next(x for x in pending["attempts"] if x["id"] == job["id"])
    assert row["calls"] == 2 and row["follow_ups"] == 1
    assert "没有提到" in str(row) and "猜是梧桐" not in str(row) and "哪一行" not in str(row)
    assert results(pending)["tree"] == ("ready", None) and results(pending)["ending"] == (
        "waiting",
        None,
    )
    await decide(e, "review", target=job["id"], accept=True, note="已按原文核对")
    accepted = await get(e, wid)
    assert results(accepted)["tree"] == ("accepted", job["id"]) and results(accepted)["ending"] == (
        "ready",
        None,
    )
    assert results(accepted)["spot"] == ("ready", None)
    await decide(e, "plan", steps=[accepted["plan"][0]])
    changed = await get(e, wid)
    assert results(changed) == {"opening": ("draft", ref)}
    retired = next(x for x in changed["attempts"] if x["id"] == job["id"])
    assert retired["superseded"] and not retired["receipt"]
    assert "核对树种" not in str(retired)


async def broken(e, loss, when):
    win, wid = await create(e, "deliver")
    nodes = [
        dict(name="start", task="开场"),
        dict(name="other", task="独立页"),
        dict(name="end", task="结尾", requires=["start"]),
    ]
    await decide(e, "plan", steps=nodes)
    refs = {}
    for key, body in zip(
        ("start", "other", "end"), ("开场必须核对", "独立页可用", "结尾依赖开场"), strict=True
    ):
        await decide(e, "write", step=key, text=body)
        refs[key] = (await get(e, wid))["latest"]
    if when == "queued":
        await submit(e, wid)
        assert (await get(e, wid))["state"] == "delivering"
    async with session_scope() as db:
        w = await db.get(WorkRow, wid)
        ev = await db.get(WorkEvent, (wid, refs["start"]))
        if loss == "removed":
            await db.delete(ev)
        elif loss == "activity":
            ev.activity_id = None
        elif loss == "source":
            row = await db.get(ActivityRow, ev.activity_id)
            row.source_event_ids = ["work:another"]
        elif loss == "receipt":
            row = await db.get(ActivityRow, ev.activity_id)
            row.attention = {**row.attention, "receipt_ref": "unrelated"}
        elif loss == "content":
            ev.data = {**ev.data, "body": "同号改动", "digest": digest("同号改动")}
        elif loss == "step":
            ev.data = {**ev.data, "step": "other"}
        elif loss == "duplicate":
            done = w.progress["done"]
            w.progress = {**w.progress, "done": {**done, "start": done["other"]}}
    return win, wid, refs


@pytest.mark.parametrize("when", ["continue", "queued"])
@pytest.mark.parametrize(
    "loss", ["none", "removed", "activity", "receipt", "source", "content", "step", "duplicate"]
)
async def test_cannot_confirm_a_missing_intermediate_artifact(logged_in, loss, when):
    e = logged_in
    win, wid, refs = await broken(e, loss, when)
    state = await get(e, wid)
    if when == "queued":
        assert await delivery.dispatch(e.settings)
        assert await messages(win) == (["结尾依赖开场"] if loss == "none" else [])
        return
    if loss == "none":
        assert not state["sources_changed"]
        await submit(e, wid)
        assert await delivery.dispatch(e.settings)
        assert await messages(win) == ["结尾依赖开场"]
        return
    assert state["sources_changed"] and not state["latest"] and not state["plan"]
    await get(e, wid, f"/artifacts/{refs['end']}", 404)
    await command(e, wid, "refresh")
    view = await decide(e, "ask", text="重核开场？")
    assert "结尾依赖开场" not in str(view) and "同号改动" not in str(view)
    assert view["已读回的最新稿"]["ref"] == refs["other"]
    assert set(view["已核验步骤"]) == {"other"}
    assert results(await get(e, wid))["other"] == ("draft", refs["other"])
    await get(e, wid, f"/artifacts/{refs['end']}", 404)
    assert await messages(win) == []


@pytest.mark.parametrize("loss", ["intact", "first", "last", "activity", "review"])
async def test_last_cycle_requires_the_basis_of_the_verified_work(logged_in, loss):
    e = logged_in
    _, wid = await create(e, "none", due=utcnow().isoformat(), interval_days=1)
    await decide(
        e, "plan", steps=[dict(name="a", task="选题"), dict(name="b", task="正文", requires=["a"])]
    )
    await decide(e, "write", step="a", text="槐树下")
    first = (await get(e, wid))["latest"]
    await decide(e, "write", step="b", text="槐树下的花香")
    ref = (await get(e, wid))["latest"]
    await submit(e, wid)
    assert (await get(e, wid))["last_cycle"] == ref
    async with session_scope() as db:
        ev = await db.get(WorkEvent, (wid, first if loss in {"first", "activity"} else ref))
        if loss in {"first", "last"}:
            ev.data = {**ev.data, "body": "同号改动", "digest": digest("同号改动")}
        elif loss == "activity":
            await db.delete(await db.get(ActivityRow, ev.activity_id))
        elif loss == "review":
            from sqlalchemy import select

            proof = await db.scalar(
                select(WorkEvent).where(WorkEvent.work_id == wid, WorkEvent.kind == "verified")
            )
            proof.data = {**proof.data, "ref": first}
    ok = loss == "intact"
    current = await get(e, wid)
    assert not current["sources_changed"] and current["state"] == "ready" and not current["latest"]
    assert current["last_cycle"] == (ref if ok else None)
    await get(e, wid, f"/artifacts/{ref}", 200 if ok else 404)


@pytest.mark.parametrize("loss", ["intact", "content", "missing", "receipt", "review"])
async def test_no_delivery_or_preview_for_an_unconfirmed_simple_draft(logged_in, loss):
    from sqlalchemy import select

    e = logged_in
    win, wid = await create(e, "deliver")
    await decide(e, "write", text="山林")
    ref = (await get(e, wid))["latest"]
    await submit(e, wid)
    async with session_scope() as db:
        ev = await db.get(WorkEvent, (wid, ref))
        if loss == "content":
            ev.data = {**ev.data, "body": "同号新稿", "digest": digest("同号新稿")}
        elif loss == "missing":
            await db.delete(ev)
        elif loss == "receipt":
            row = await db.get(ActivityRow, ev.activity_id)
            row.attention = None
        elif loss == "review":
            proof = await db.scalar(
                select(WorkEvent).where(WorkEvent.work_id == wid, WorkEvent.kind == "verified")
            )
            await db.delete(proof)
    ok = loss == "intact"
    item = await get(e, wid)
    assert item["sources_changed"] != ok and item["latest"] == (ref if ok else None)
    await get(e, wid, f"/artifacts/{ref}", 200 if ok else 404)
    assert await delivery.dispatch(e.settings)
    assert await messages(win) == (["山林"] if ok else [])


@pytest.mark.parametrize("loss", ["intact", "lost", "retracted", "forgotten"])
async def test_life_keeps_the_lawful_decision_but_no_broken_preview(logged_in, loss):
    from datetime import timedelta

    from tests.integration.test_work_life_feedback import choose
    from tests.integration.test_work_preservation import fact
    from tests.integration.test_work_sources import correct

    e = logged_in
    t = utcnow()
    await choose(e, t, action="work", goal="写清晨的海灯")
    (item,) = (await e.client.get("/v1/work")).json()
    wid = item["id"]
    sign = await fact("morninglamp", "白色灯塔")
    await decide(e, "search", text="morninglamp")
    await decide(e, "write", text="海边的清晨")
    ref = (await get(e, wid))["latest"]
    await decide(e, "stop", note="白色灯塔的段落先放下")
    if loss == "lost":
        async with session_scope() as db:
            await db.delete(await db.get(WorkEvent, (wid, ref)))
    if loss == "retracted":
        await correct(sign)
    if loss == "forgotten":
        await command(e, wid, "forget")
    seen = await choose(e, t + timedelta(days=1), action="rest")
    if loss in {"forgotten", "retracted"}:
        assert not seen
        return
    (row,) = seen
    assert row["id"] == wid and row["state"] == "cancelled" and not row["可继续"]
    assert row["现存稿号"] == (ref if loss == "intact" else None)
    assert ("白色灯塔" in str(seen)) == (loss == "intact")
    assert row["上次观察"] == ({"saved": ref} if loss == "intact" else {})


@pytest.mark.parametrize(
    "case",
    [
        "earlier",
        "later",
        "legacy",
        "both",
        "read",
        "optional",
        "partial",
        "old_both",
        "old_earlier",
    ],
)
async def test_saved_branch_uses_the_evidence_available_when_written(logged_in, case):
    """A new possible input cannot qualify a scene that used a different draft."""
    e = logged_in
    win, wid = await create(e, "deliver")
    alternatives = ["bridge", "fog"]
    await decide(
        e,
        "plan",
        steps=[
            dict(name="bridge", task="桥边线索", required=False),
            dict(name="fog", task="天气线索", required=False),
            dict(
                name="scene",
                task="序幕",
                **({"optional": alternatives} if case == "optional" else {"any_of": alternatives}),
            ),
            dict(name="body", task="正文", requires=["scene"]),
        ],
    )

    async def save(name, body):
        await decide(e, "write", step=name, text=body)
        return (await get(e, wid))["latest"]

    bridge, fog = "桥边停着旧车。", "山雾渐浓。"
    original = case in {"earlier", "old_earlier"}
    if original or case in {"both", "optional", "old_both"}:
        other = await save("fog", fog)
    if not original:
        lost = await save("bridge", bridge)
    if case == "read":
        other = await save("fog", fog)
        await decide(e, "read", ref=lost)
    line = fog if original else bridge
    scene = await save("scene", line + "灯亮了。")
    if original:
        lost = await save("bridge", bridge)
    elif case in {"later", "legacy", "partial"}:
        other = await save("fog", fog)
    await decide(e, "read", ref=scene)
    body = await save("body", line + "灯亮了，邮差出发了。")
    async with session_scope() as db:
        event = await db.get(WorkEvent, (wid, lost))
        event.activity_id = None
        if case in {"partial", "legacy", "old_both", "old_earlier"}:
            # Older versions only stamped the step, sources and accepted reviews.
            w = await db.get(WorkRow, wid)
            done, inputs = dict(w.progress["done"]), dict(w.progress["evidence_inputs"])
            for key, proof in done.items():
                inputs[key] = {"proof": digest([[key, proof], {}]), "sources": []}
            if case == "partial":
                # A previous recovery already removed the sole earlier choice.
                del done["bridge"], inputs["bridge"]
            w.progress = {**w.progress, "done": done, "evidence_inputs": inputs}
    assert (await get(e, wid))["sources_changed"]
    await command(e, wid, "refresh")
    # Retaining a sound draft never carries consent over to a new revision.
    assert (await get(e, wid))["delivery"]["state"] == "permission"
    assert not await delivery.dispatch(e.settings) and not await messages(win)
    await command(e, wid, "allow_delivery", text="deliver")
    view = await decide(e, "submit", ref=body, note="按原序幕交稿")
    if original:
        assert set(view["已核验步骤"]) == {"fog", "scene", "body"}
        assert await delivery.dispatch(e.settings)
        assert await messages(win) == [fog + "灯亮了，邮差出发了。"]
        return
    assert not await delivery.dispatch(e.settings)
    assert await messages(win) == []
    assert set(view["已核验步骤"]) == {"fog"}
    assert view["已读回的最新稿"]["ref"] == other and bridge not in str(view)
    for ref in (scene, body):
        await get(e, wid, f"/artifacts/{ref}", 404)
    assert results(await get(e, wid))["scene"] == ("ready", None)
    await save("scene", fog + "天晴了。")
    assert results(await get(e, wid))["body"] == ("ready", None)
    assert await messages(win) == []


@pytest.mark.parametrize("action", ["read", "check"])
@pytest.mark.parametrize(
    "path", ["older", "paused", "latest", "twice", "undeclared", "reset", "new", "pruned"]
)
async def test_actual_read_from_before_the_step_stamp_upgrade(logged_in, action, path):
    """Reconstruct the last observation, not simply the largest prior draft number."""
    e = logged_in
    win, wid = await create(e, "deliver")
    nodes = [
        dict(name="route", task="路线", required=False),
        dict(name="weather", task="天气", required=False),
        dict(
            name="post",
            task="写一张明信片",
            any_of=[] if path in {"undeclared", "new"} else ["weather", "route"],
        ),
    ]
    await decide(e, "plan", steps=nodes)
    first, second = "从石桥走到湖畔。", "天空放晴。"
    await decide(e, "write", step="route", text=first)
    old = (await get(e, wid))["latest"]
    await decide(e, "write", step="weather", text=second)
    newest = (await get(e, wid))["latest"]

    async def inspect(ref, text):
        await decide(e, action, ref=ref, **({"text": text} if action == "check" else {}))

    if path != "latest":
        await inspect(old, first)
    if path in {"latest", "twice"}:
        await inspect(newest, second)
    if path == "paused":
        await command(e, wid, "pause")
        await command(e, wid, "resume")
    if path == "reset":
        await decide(e, "plan", steps=nodes)
    retained = path in {"latest", "twice", "reset"}
    letter = (second if retained else first) + "见字如面。"
    view = await decide(e, "write", step="post", text=letter)
    assert view["已读回的最新稿"]["ref"] == newest
    if path != "reset":
        assert view["上一步观察"]["ref"] == (newest if retained else old)
    ref = (await get(e, wid))["latest"]
    async with session_scope() as db:
        row = await db.get(WorkRow, wid)
        if path != "new":
            inputs = {
                k: {"proof": digest([[k, v], {}]), "sources": []}
                for k, v in row.progress["done"].items()
            }
            row.progress = {**row.progress, "evidence_inputs": inputs}
            if path == "pruned":
                # A prior recovery lost the step binding as well as its draft.
                done = dict(row.progress["done"])
                del done["route"], inputs["route"]
                row.progress = {**row.progress, "done": done, "evidence_inputs": inputs}
        await db.delete(await db.get(WorkEvent, (wid, old)))
    assert (await get(e, wid))["sources_changed"]
    await command(e, wid, "refresh")
    # Retaining a sound draft never carries consent over to a new revision.
    assert (await get(e, wid))["delivery"]["state"] == "permission"
    assert not await delivery.dispatch(e.settings) and not await messages(win)
    await command(e, wid, "allow_delivery", text="deliver")
    view = await decide(e, "submit", ref=ref, note="已核对原稿")
    assert bool(await delivery.dispatch(e.settings)) == retained
    assert await messages(win) == ([letter] if retained else [])
    assert ("post" in view["已核验步骤"]) == retained
    assert first not in str(view)
    await get(e, wid, f"/artifacts/{ref}", 200 if retained else 404)


@pytest.mark.parametrize("legacy", [True, False])
@pytest.mark.parametrize("read", [True, False])
async def test_replan_checks_explicit_reads_without_affecting_unrelated_work(
    logged_in, legacy, read
):
    e = logged_in
    _, wid = await create(e, "none")
    plan = [dict(name="a", task="地名"), dict(name="b", task="颜色"), dict(name="c", task="成稿")]
    await decide(e, "plan", steps=plan)
    await decide(e, "write", step="a", text="东角")
    a = (await get(e, wid))["latest"]
    await decide(e, "write", step="b", text="淡蓝")
    if read:
        await decide(e, "read", ref=a)
    await decide(e, "write", step="c", text="在东角散步" if read else "偏蓝的海")
    ref = (await get(e, wid))["latest"]
    if legacy:
        async with session_scope() as db:
            w = await db.get(WorkRow, wid)
            inputs = {
                k: {"proof": digest([[k, v], {}]), "sources": []}
                for k, v in w.progress["done"].items()
            }
            w.progress = {**w.progress, "evidence_inputs": inputs}
    await decide(e, "plan", steps=[dict(name="a", task="村名"), *plan[1:]])
    earlier = await get(e, wid)
    assert results(earlier)["b"][0] == "draft"
    assert results(earlier)["c"] == (("ready", None) if read else ("draft", ref))
    await get(e, wid, f"/artifacts/{ref}", 404 if read else 200)
