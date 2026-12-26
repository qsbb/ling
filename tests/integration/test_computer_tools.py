"""A control-plane record can point at a run without copying its material."""

from ling.domains.desktop import computer_use as cu
from ling.infra.db import session_scope
from tests.integration.test_computer_use import GOAL, MATERIAL, ROOT
from tests.integration.test_computer_use import wire as wire
from tests.integration.test_computer_work import link, queue
from tests.integration.test_tool_activity import BASE


async def feed(wire):
    response = await wire.http.get(BASE)
    assert response.status_code == 200, response.text
    assert all(text not in response.text for text in (MATERIAL, GOAL, "示例编辑区", "示例说明"))
    return [row for row in response.json()["events"] if row.get("computer")]


async def test_manual_confirmation_projects_only_the_status_for_the_grant_owner(wire):
    await wire.grant(confirm_input=True)
    task = await wire.start()
    await wire.send(wire.observation(await wire.watch()))
    await wire.recv("unwatch")
    (event,) = await feed(wire)
    assert event == {
        "id": task["id"],
        "at": event["at"],
        "computer": "manual",
        "scope": None,
        "steps": [{"tool": "computer_use", "status": "awaiting_confirmation"}],
    }
    assert (await wire.command(task, "pause")).status_code == 200
    assert (await feed(wire))[0]["steps"][0]["status"] == "paused"
    async with session_scope() as db:
        (await db.get(cu.Grant, "grant_a")).owner = "different_owner"
    assert not await feed(wire)
    assert not (await wire.http.get(ROOT, params={"focus": task["id"]})).json()["runs"]


async def test_private_window_hidden_after_isolation_and_old_input_is_cancelled(wire):
    win = (await wire.http.post("/v1/sessions", json={"title": "渡口稿件"})).json()["session_id"]
    wid = await link(wire, window_id=win)
    run, _, _ = await queue(wire, wid)
    (event,) = await feed(wire)
    assert event["computer"] == "work" and event["id"] == run["id"] and win not in str(event)
    assert (await wire.http.put("/v1/isolation", json={"mode": "sealed"})).is_success
    assert not await feed(wire)
    await wire.pulse()
    await wire.until(lambda data: data["runs"][0]["state"] == "ended")
    async with session_scope() as db:
        assert not (await db.get(cu.Run, run["id"])).sealed


async def test_task_link_can_select_a_specific_older_run_and_pause_only_that_task(wire):
    await wire.grant()
    records = [await wire.start(goal=f"测例 {i}") for i in range(21)]
    first, last = records[0], records[-1]
    assert first["id"] not in [run["id"] for run in (await wire.status())["runs"]]
    chosen = (await wire.http.get(ROOT, params={"focus": first["id"]})).json()["runs"][0]
    assert chosen["id"] == first["id"]
    assert (await wire.command(chosen, "pause")).status_code == 200
    assert (await wire.detail(last))["state"] == "queued"
    assert (await wire.detail(chosen))["state"] == "paused"
