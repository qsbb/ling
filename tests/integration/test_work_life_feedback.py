"""The next life choice gets evidence, even when the author stopped without leaving a note."""

from datetime import timedelta

import pytest

from ling.infra.db import session_scope
from ling.infra.models import WorkAttempt, WorkEvent, utcnow
from ling.kernel.independent_activity import consider
from tests.integration.test_solitude import _start
from tests.integration.test_work import Model, advance, command, get, post
from tests.integration.test_work_tools import invoke


async def choose(e, now, **choice):
    m = Model(choice)
    await consider(e.settings, m, now=now, **await _start(e, now))
    return m.inputs[0]["自己在做或做过的事"]


@pytest.mark.parametrize("case", ["changed", "same_lines", "lost_draft", "bad_receipt"])
async def test_stopped_after_comparison(logged_in, case):
    e = logged_in
    start = utcnow()
    await choose(e, start, action="work", goal="写海灯")
    (work,) = (await e.client.get("/v1/work")).json()
    wid = work["id"]

    async def step(**action):
        assert await advance(e.settings, Model(action), clock=lambda: start)

    await step(action="write", text="潮湿木船\n灯")
    old = (await get(e, wid))["latest"]
    new_body = "潮湿木船\r\n灯" if case == "same_lines" else "潮湿木船\n出港"
    await step(action="write", text=new_body)
    new = (await get(e, wid))["latest"]
    assert old != new
    await step(**invoke("work.inspect", ref=new, compare=old))
    assert await advance(e.settings, Model(), clock=lambda: start)
    await step(action="stop")
    item = await get(e, wid)
    assert item["state"] == "cancelled"
    call = next(a for a in item["attempts"] if a["runner"] == "tool")
    assert call["state"] == "succeeded"
    async with session_scope() as db:
        if case == "lost_draft":
            row = await db.get(WorkEvent, (wid, new))
            row.data = {**row.data, "body": "无依据的新内容"}
        if case == "bad_receipt":
            a = await db.get(WorkAttempt, call["id"])
            a.receipt = {**a.receipt, "data": "未签入原经历的替代结果"}

    win = (await e.client.post("/v1/sessions", json={"title": "私聊"})).json()["session_id"]
    await post(e, dict(objective="私聊题目", window_id=win))
    (seen,) = await choose(e, start + timedelta(days=1), action="rest")
    assert seen["id"] == wid and seen["便笺"] is None
    assert "潮湿木船" not in str(seen)
    assert seen["现存稿号"] == (None if case == "lost_draft" else new)
    if case in {"bad_receipt", "lost_draft"}:
        assert not seen["上次观察"]
    else:
        assert seen["上次观察"] == {
            "tool": "work.inspect",
            "refs": [new, old],
            "逐行内容相同": case == "same_lines",
        }
    await command(e, wid, "forget")
    assert await choose(e, start + timedelta(days=2), action="rest") == []


async def test_failed_attempt_cannot_replace_the_saved_draft(logged_in):
    e = logged_in
    start = utcnow()
    await choose(e, start, action="work", goal="写灯塔")
    writer = Model(
        dict(action="write", text="灯塔旧事"),
        invoke("clock.now", tz="Invalid/Region"),
        dict(action="stop"),
    )
    for _ in range(4):
        assert await advance(e.settings, writer, clock=lambda: start)
    assert writer.inputs[-1]["上一步观察"]["outcome"] == "failed"
    (found,) = await choose(e, start + timedelta(days=1), action="rest")
    assert found["现存稿号"] == writer.inputs[1]["上一步观察"]["saved"]
    assert found["上次观察"] == {"saved": found["现存稿号"]}
