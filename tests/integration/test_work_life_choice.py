"""Return to a private project from a real idle-time decision, without creating a copy."""

from datetime import timedelta

import pytest
from sqlalchemy import select

from ling.infra.db import session_scope
from ling.infra.models import IntentRow, WorkRow, utcnow
from ling.kernel.independent_activity import consider
from tests.integration.test_solitude import _start
from tests.integration.test_work import Model, command, configure, get, post
from tests.integration.test_work_focus import activate, decide


async def create_self(e, now, text):
    m = Model(dict(action="work", goal=text))
    await consider(e.settings, m, now=now, **await _start(e, now))
    entries = (await e.client.get("/v1/work")).json()
    return next(item["id"] for item in entries if item["objective"] == text)


@pytest.mark.parametrize(
    "answer",
    [
        "resume_work",
        "rest",
        "disabled",
        "private",
        "future",
        "paused",
        "revised",
        "changed_persona",
        "chat",
    ],
)
async def test_life_may_prefer_a_current_private_work_or_leave_it_alone(logged_in, answer):
    e = logged_in
    base = utcnow() - timedelta(days=4)
    a = await create_self(e, base, "山中看云")
    b = await create_self(e, base + timedelta(days=1), "收集海浪")
    win = (await e.client.post("/v1/sessions", json={"title": "私聊"})).json()["session_id"]
    owner = await post(
        e,
        dict(
            objective="不能混入生活选择的私事",
            window_id=win,
            due=(base + timedelta(days=2)).isoformat(),
        ),
    )
    now = utcnow()
    if answer == "paused":
        await command(e, b, "pause")
    elif answer == "future":
        await command(e, b, "reschedule", due=(now + timedelta(days=1)).isoformat())
    elif answer == "disabled":
        await configure(e, enabled=False)
    signal = await _start(e, now)

    async def choice():
        if answer == "changed_persona":
            await activate(e, "我想看云")
        if answer == "revised":
            await command(e, b, "revise", text="换个写法")
        if answer == "rest":
            return dict(action="rest")
        if answer == "chat":
            await post(e, dict(objective="另一件事", window_id=win), key="chat")
        return dict(action="resume_work", target=owner["id"] if answer == "private" else b)

    route = Model(choice)
    await consider(e.settings, route, now=now, **signal)
    view = route.inputs[0]
    assert "不能混入生活选择的私事" not in str(view) and owner["id"] not in str(view)
    if answer == "disabled":
        assert "自己在做或做过的事" not in view
        await configure(e, enabled=True)
    else:
        shown = {entry["id"]: entry for entry in view["自己在做或做过的事"]}
        assert set(shown) == {a, b}
        assert shown[b]["可继续"] is (answer not in {"paused", "future"})
    if answer in {"rest", "resume_work"}:
        replay = Model(dict(action="work", goal="重复的原计划"))
        await consider(e.settings, replay, now=now, **signal)
        assert not replay.inputs
    if answer == "chat":
        # An unrelated private request does not alter the existing work.
        assert "另一件事" not in str(view)
    async with session_scope() as db:
        mine = list(await db.scalars(select(WorkRow).where(WorkRow.subject_id.is_(None))))
        assert {row.id for row in mine} == {a, b}
        assert not await db.scalar(
            select(IntentRow.id).where(
                IntentRow.dedupe_key == "initiative:" + signal["source_activity_id"]
            )
        )
    active = await decide(e, now, action="write", text="继续动笔")
    assert active["目标"] == ("收集海浪" if answer in {"resume_work", "chat"} else "山中看云")
    selected = b if answer in {"resume_work", "chat"} else a
    assert (await get(e, selected))["latest"] is not None
