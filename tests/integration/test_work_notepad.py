"""One approved Notepad job, with a real local companion and a synthetic editor."""

import asyncio
from datetime import timedelta

import pytest
from sqlalchemy import select

from ling.infra.db import session_scope
from ling.infra.models import DesktopTaskRow, utcnow
from ling.kernel.work import calls
from tests.integration import test_desktop_tasks as desktop
from tests.integration.test_desktop_tasks import linked as linked
from tests.integration.test_work import Model, advance, command, configure, get, post
from tests.integration.test_work_branches import decide
from tests.integration.test_work_tools import invoke

NOTE = "这一站，海棠路。\n下一站，月河。"


async def staged(e):
    await configure(e, background_tools=["desktop"])
    menu = (await e.client.get("/v1/work-sources")).json()
    target = next(x for x in menu if x["ref"] == "notepad:paired")
    assert "Windows 验收机" in target["name"]
    wid = (await post(e, dict(objective="把短文写到我配对的记事本", job=target["ref"])))["id"]
    empty = await decide(e, "write", text=NOTE)
    assert "desktop.write" not in str(empty["可用工具"])
    ref = (await get(e, wid))["latest"]
    m = Model(invoke("desktop.write", ref=ref))
    assert await advance(e.settings, m)
    assert any(item["id"] == "desktop.write" for item in m.inputs[0]["可用工具"])
    aid = next(a for a in (await get(e, wid))["attempts"] if a["state"] == "approval")
    assert aid["tool_proposal"]["args"] == dict(text=NOTE)
    assert aid["tool_proposal"]["destination"] == "Windows 验收机"
    assert not await tasks()
    return wid, aid["id"]


async def tasks():
    async with session_scope() as db:
        return list(await db.scalars(select(DesktopTaskRow)))


async def queue(e):
    wid, aid = await staged(e)
    await command(e, wid, "approve_tool", target=aid)
    assert not await tasks()
    await asyncio.gather(calls.dispatch(e.settings), calls.dispatch(e.settings))
    assert len(await tasks()) == 1
    job = (await tasks())[0]
    assert job.id == aid and job.state == "queued" and job.source == "work"
    assert job.text == NOTE
    return wid, aid


@pytest.mark.parametrize("case", ["verified", "mismatch"])
async def test_notepad_acceptance_does_not_replace_readback(logged_in, linked, case):
    e = logged_in
    owner, companion = linked
    wid, aid = await queue(e)
    spent = (await get(e, wid))["spent"]
    assert not await advance(e.settings, Model())
    assert (await get(e, wid))["spent"] == spent
    row = (await owner.get(desktop.PATH)).json()
    assert row["tasks"][0]["source"] == "work"
    if case == "verified":
        editor = desktop.TestEditor()
        runner = desktop.DesktopCompanion(companion, editor)
        await runner.tick()
        await runner.tick()
        assert editor.text == NOTE.replace("\n", "\r\n") and editor.steps == [
            "opened",
            "written",
            "read",
        ]
    else:
        task = await desktop._claim(companion)
        for step in ("opened", "written"):
            assert await desktop._report(companion, task, step)
        assert await desktop._report(companion, task, "verified", readback="不相干的稿件")
    future = utcnow() + timedelta(seconds=7)
    assert await calls.dispatch(e.settings, clock=lambda: future)
    model = Model(dict(action="ask", text="请确认后续安排"))
    assert await advance(e.settings, model, clock=lambda: future)
    obs = model.inputs[0]["上一步观察"]
    assert obs["call"] == aid and obs["verified"] is (case == "verified")
    assert obs["outcome"] == ("succeeded" if case == "verified" else "failed")
    assert NOTE not in str(obs)
    events = await get(e, wid, "/events")
    assert len([r for r in events if r["kind"] == "tool_result" and r["activity"]]) == int(
        case == "verified"
    )
    assert len(await tasks()) == 1 and not await desktop._claim(companion)


@pytest.mark.parametrize("case", ["cancel", "pause", "withdraw", "forget", "stop_tool", "settings"])
async def test_queued_work_stops_before_the_desktop_claim(logged_in, linked, case):
    e = logged_in
    owner, companion = linked
    wid, aid = await queue(e)
    if case == "settings":
        await configure(e, background_tools=[])
    else:
        await command(e, wid, case, **({"target": aid} if case == "stop_tool" else {}))
    assert not await desktop._claim(companion)
    assert not any(t.state in {"queued", "running"} for t in await tasks())
    if case == "forget":
        assert all(t.text != NOTE for t in await tasks())
    # A new, unrelated manual write still has its own permission.
    manual = await desktop._queue(owner)
    task = await desktop._claim(companion)
    assert task["id"] == manual["id"] and task["text"] == desktop.NOTE


async def test_unconfirmed_desktop_does_not_replay_after_resume(logged_in, linked):
    e = logged_in
    _, companion = linked
    wid, aid = await queue(e)
    task = await desktop._claim(companion)
    assert await desktop._report(companion, task, "opened")
    await command(e, wid, "pause")
    assert not await desktop._report(companion, task, "written")
    await command(e, wid, "resume")
    item = await get(e, wid)
    assert next(x for x in item["attempts"] if x["id"] == aid)["state"] == "unknown"
    m = Model(invoke("desktop.write", ref=item["latest"]))
    assert await advance(e.settings, m)
    assert any(x["state"] == "unknown" for x in m.inputs[0]["调用记录"])
    assert len([a for a in (await get(e, wid))["attempts"] if a["runner"] == "tool"]) == 1
    assert not await desktop._claim(companion)
    assert len(await tasks()) == 1


async def test_approval_dies_with_original_pairing(logged_in, linked):
    e = logged_in
    owner, _ = linked
    wid, aid = await staged(e)
    token = await desktop._pair(owner)
    async with desktop._client(e, token) as replacement:
        assert not await desktop._claim(replacement)
        assert (await owner.put(f"{desktop.PATH}/control", json={"paused": False})).is_success
        item = await get(e, wid)
        assert NOTE not in str(item["attempts"])
        await post(
            e,
            dict(action="approve_tool", target=aid, expected=item["version"]),
            path=f"/{wid}/commands",
            key="late",
            code=409,
        )
        assert not await desktop._claim(replacement)
        assert not await tasks()


@pytest.mark.parametrize("action", ["pause", "cancel"])
async def test_companion_verification_precedes_control_even_if_worker_was_offline(
    logged_in, linked, action
):
    e = logged_in
    _, companion = linked
    wid, aid = await queue(e)
    runner = desktop.DesktopCompanion(companion, desktop.TestEditor())
    await runner.tick()
    assert (await tasks())[0].step == "verified"
    await command(e, wid, action)
    item = await get(e, wid)
    assert item["state"] == ("paused" if action == "pause" else "cancelled")
    attempt = next(x for x in item["attempts"] if x["id"] == aid)
    assert attempt["state"] == "succeeded" and attempt["receipt"]["verified"]
    assert not await calls.dispatch(e.settings, clock=lambda: utcnow() + timedelta(hours=1))
    records = [x for x in await get(e, wid, "/events") if x["kind"] == "tool_result"]
    assert len(records) == 1 and records[0]["activity"]
    assert not await desktop._claim(companion)


@pytest.mark.parametrize("action", ["forget", "cancel", "domain"])
async def test_desktop_owns_forgetting_only_the_named_work_text(logged_in, linked, action):
    from ling.domains.desktop.service import work_task
    from ling.infra.db import session_scope

    e = logged_in
    owner, companion = linked
    wid, aid = await queue(e)
    runner = desktop.DesktopCompanion(companion, desktop.TestEditor())
    await runner.tick()
    await runner.tick()
    future = utcnow() + timedelta(seconds=5)
    assert await calls.dispatch(e.settings, clock=lambda: future)
    manual = await desktop._queue(owner)
    if action == "domain":
        async with session_scope() as db:
            assert not await work_task(db, e.settings.actor_id, manual["id"], utcnow(), forget=True)
            assert await work_task(db, e.settings.actor_id, aid, utcnow(), forget=True)
    else:
        await command(e, wid, action)
    by_id = {t.id: t for t in await tasks()}
    assert by_id[aid].text == (NOTE if action == "cancel" else "")
    assert by_id[manual["id"]].text == desktop.NOTE
    assert (await desktop._claim(companion))["id"] == manual["id"]
