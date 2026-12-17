"""Writing the same words again needs a new draft and the owner's explicit decision."""

from datetime import timedelta

import pytest

from ling.infra.models import utcnow
from ling.kernel.work import calls, delivery
from tests.integration import test_desktop_tasks as desktop
from tests.integration.test_desktop_tasks import linked as linked
from tests.integration.test_work import Model, advance, command, get, post
from tests.integration.test_work_job_terms import agreement, write_note
from tests.integration.test_work_notepad import NOTE, tasks
from tests.integration.test_work_terms import messages
from tests.integration.test_work_tools import invoke


@pytest.mark.parametrize(
    "case", ["revise", "revert", "different", "same_ref", "withdraw", "unknown"]
)
async def test_repeat_depends_on_both_version_and_prior_outcome(logged_in, linked, case):
    e = logged_in
    _, companion = linked
    wid, win = await agreement(e, required=case != "revise")
    if case == "unknown":
        clock = utcnow() + timedelta(seconds=5)
        assert await advance(e.settings, Model(dict(action="write", text=NOTE)))
        ref = (await get(e, wid))["latest"]
        assert await advance(e.settings, Model(invoke("desktop.write", ref=ref)))
        original = next(
            a["id"] for a in (await get(e, wid))["attempts"] if a["state"] == "approval"
        )
        await command(e, wid, "approve_tool", target=original)
        assert await calls.dispatch(e.settings)
        task = await desktop._claim(companion)
        assert await desktop._report(companion, task, "opened")
        await command(e, wid, "pause")
        assert (
            next(a["state"] for a in (await get(e, wid))["attempts"] if a["id"] == original)
            == "unknown"
        )
    else:
        original, ref, clock = await write_note(e, wid, companion)
        assert (await get(e, wid))["job_check"]["passed"]

    async def run(decision):
        assert await advance(e.settings, Model(decision), clock=lambda: clock)

    if case in {"revise", "unknown", "withdraw"}:
        await command(e, wid, "revise", text="必须写入这篇原文", require_job=True)
    if case == "revert":
        await run(dict(action="write", text="短暂的另一稿"))
    body = "新写的文字" if case == "different" else NOTE
    if case != "same_ref":
        await run(dict(action="write", text=body))
    current = await get(e, wid)
    new = current["latest"]
    assert (new == ref) is (case == "same_ref")
    assert current["job_check"] == {
        "kind": "notepad",
        "required": True,
        "passed": case == "same_ref",
    }
    await run(invoke("desktop.write", ref=new))
    awaiting = await get(e, wid)
    requests = [a for a in awaiting["attempts"] if a["state"] == "approval"]
    assert len(await tasks()) == 1
    if case in {"same_ref", "unknown"}:
        assert not requests and not await desktop._claim(companion)
        return
    (request,) = requests
    again = case != "different"
    assert request["tool_proposal"]["rewrite"] is again
    assert request["tool_proposal"]["args"]["text"] == body
    assert request["id"] != original
    plain = "approve_tool"
    warned = "approve_rewrite"
    await post(
        e,
        dict(action=plain if again else warned, expected=awaiting["version"], target=request["id"]),
        key="wrong-choice",
        path=f"/{wid}/commands",
        code=409,
    )
    assert not await desktop._claim(companion) and not await messages(win)
    if case == "withdraw":
        await command(e, wid, "withdraw")
        assert not await calls.dispatch(e.settings, clock=lambda: clock)
        assert len(await tasks()) == 1
        return
    consent = dict(
        action=warned if again else plain, expected=awaiting["version"], target=request["id"]
    )
    for _ in range(2):
        await post(e, consent, key="approval-2", path=f"/{wid}/commands")
    assert await calls.dispatch(e.settings, clock=lambda: clock)
    assert not (await get(e, wid))["job_check"]["passed"]
    assert not await calls.dispatch(e.settings, clock=lambda: clock)
    runner = desktop.DesktopCompanion(companion, desktop.TestEditor())
    await runner.tick()
    await runner.tick()
    clock += timedelta(seconds=6)
    assert await calls.dispatch(e.settings, clock=lambda: clock)
    assert (await get(e, wid))["job_check"]["passed"]
    assert {task.id for task in await tasks()} == {original, request["id"]}
    await run(dict(action="submit", ref=new, note="按当前稿回读"))
    if case == "revise":
        assert (await get(e, wid))["delivery"]["state"] == "permission"
        assert not await delivery.dispatch(e.settings, clock=lambda: clock)
        assert not await messages(win)
        await command(e, wid, "allow_delivery", text="deliver")
    assert await delivery.dispatch(e.settings, clock=lambda: clock)
    assert not await delivery.dispatch(e.settings, clock=lambda: clock)
    assert await messages(win) == [body]
