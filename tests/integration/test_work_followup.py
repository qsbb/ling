"""Parent follow-up, replies and adoption have different effects and evidence."""

import pytest
from sqlalchemy import select

from ling.infra.db import session_scope
from ling.infra.models import WorkAttempt, WorkEvent
from ling.kernel.work import children
from tests.integration.test_work import Model, advance, command, configure, get, post
from tests.integration.test_work_branches import decide


async def start(e, *, budget=32):
    await configure(e, internal=True, budget=budget)
    wid = (await post(e, dict(objective="未公开的完整故事")))["id"]
    await decide(e, "write", text="不可见的私人日记")
    await decide(e, "write", text="摘录中只有槐树。")
    ref = (await get(e, wid))["latest"]
    await decide(e, "delegate", runner="internal", text="核对树种", ref=ref)
    return wid, ref, (await attempt(e, wid))["id"]


async def attempt(e, wid):
    return next(x for x in (await get(e, wid))["attempts"] if x["runner"] == "internal")


async def child(e, action, text=None):
    model = Model(dict(action=action, text=text))
    assert await children.advance(e.settings, model)
    (view,) = model.inputs
    assert "私人日记" not in str(view) and "完整故事" not in str(view)
    return view


async def test_follow_up_and_answer_share_the_parent_budget(logged_in):
    e = logged_in
    wid, ref, aid = await start(e)
    read = await child(e, "read")
    assert read["remaining"] == 32 - (await get(e, wid))["spent"] > 4
    first = await child(e, "return", "像是柳树")
    assert first["observation"] == "摘录中只有槐树。"
    before = await decide(e, "follow_up", target=aid, text="依据是哪句？")
    assert "follow_up" in before["动作"] and "像是柳树" in str(before["委派"])
    item = await attempt(e, wid)
    assert item["state"] == "prepared" and item["receipt"] == {}
    await decide(e, "wait", condition="children")
    ask = await child(e, "ask", "要逐字引用吗")
    assert ask["remaining"] == 32 - (await get(e, wid))["spent"] and ask["task"] == "核对树种"
    assert "像是柳树" in str(ask) and "依据是哪句" in str(ask)
    question = await decide(e, "reply", target=aid, text="请逐字引用")
    assert "要逐字引用吗" in str(question["委派"])
    result = await child(e, "return", "原文为「摘录中只有槐树。」")
    assert result["remaining"] == 32 - (await get(e, wid))["spent"] and result["answer"] == "请逐字引用"
    assert "依据是哪句" in str(result)
    before = await decide(e, "review", target=aid, accept=True, note="已核实原文与修订答复相符")
    assert "原文为" in str(before["委派"]) and "像是柳树" not in str(before["委派"])
    view = await decide(e, "submit", ref=ref, note="已核对完成")
    assert "已核实原文" in str(view["委派"]) and "像是柳树" not in str(view)
    assert (await get(e, wid))["state"] == "completed"
    async with session_scope() as db:
        a = await db.get(WorkAttempt, aid)
        assert a.package["calls"] == 4 and a.receipt["report"].startswith("原文为")
        events = list(
            await db.scalars(
                select(WorkEvent).where(WorkEvent.work_id == wid).order_by(WorkEvent.seq)
            )
        )
        assert [ev.kind for ev in events if ev.data.get("target") == aid] == [
            "delegate",
            "child",
            "follow_up",
            "child",
            "reply",
            "child",
            "review",
        ]
        assert [ev.kind for ev in events if ev.activity_id] == ["artifact", "artifact"]


@pytest.mark.parametrize("reply", ["review", "reply", "follow_up"])
async def test_parent_cannot_review_a_report_that_arrived_mid_decision(logged_in, reply):
    e = logged_in
    wid, ref, aid = await start(e)
    response = "ask" if reply == "reply" else "return"
    data = dict(action=reply, target=aid)
    data.update(
        dict(accept=True, note="对照了原稿") if reply == "review" else dict(text="请确认原文")
    )

    async def simultaneous():
        await child(e, response, "此前没有读到的答复")
        return data

    model = Model(simultaneous)
    assert await advance(e.settings, model)
    assert "此前没有读到" not in str(model.inputs)
    expected = "question" if reply == "reply" else "returned"
    assert (await attempt(e, wid))["state"] == expected
    visible = await decide(e, **data)
    assert "此前没有读到" in str(visible["委派"])
    assert (await attempt(e, wid))["state"] == ("accepted" if reply == "review" else "prepared")


@pytest.mark.parametrize("loss", ["none", "prior_report", "instruction", "saved_prompt"])
async def test_follow_up_history_has_a_real_two_sided_exchange(logged_in, loss):
    e = logged_in
    wid, ref, aid = await start(e)
    await child(e, "return", "树名还不确定")
    await decide(e, "follow_up", target=aid, text="请指出树名")
    assert (await attempt(e, wid))["state"] == "prepared"
    async with session_scope() as db:
        rows = list(
            await db.scalars(
                select(WorkEvent).where(WorkEvent.work_id == wid).order_by(WorkEvent.seq)
            )
        )
        if loss == "prior_report":
            await db.delete(next(r for r in rows if r.kind == "child"))
        if loss == "instruction":
            await db.delete(next(r for r in rows if r.kind == "follow_up"))
        if loss == "saved_prompt":
            a = await db.get(WorkAttempt, aid)
            a.package = {**a.package, "exchanges": []}
    m = Model(dict(action="return", text="校订后是槐树"))
    assert await children.advance(e.settings, m) == (loss == "none")
    if loss == "none":
        assert "请指出树名" in str(m.inputs) and "树名还不确定" in str(m.inputs)
        assert (await attempt(e, wid))["state"] == "returned"
    else:
        assert not m.inputs
        assert (await attempt(e, wid))["state"] == "cancelled"


@pytest.mark.parametrize("mode", ["cancel", "pause", "off", "revise", "stop_child", "model"])
async def test_queued_question_rechecks_the_delegate_before_any_next_read(logged_in, mode):
    e = logged_in
    wid, ref, aid = await start(e)
    await child(e, "return", "初检意见")
    await decide(e, "follow_up", target=aid, text="再说明一次原句")
    assert (await attempt(e, wid))["state"] == "prepared"
    if mode == "off":
        await configure(e, internal=False)
    elif mode == "revise":
        await command(e, wid, "revise", text="改成另一件事")
    elif mode == "stop_child":
        await command(e, wid, "stop_child", target=aid)
    elif mode == "model":
        # A fresh router has no in-memory transcript of the first conversation.
        follow = await child(e, "return", "已复查")
        assert "再说明一次原句" in str(follow) and "初检意见" in str(follow)
        return
    else:
        await command(e, wid, mode)
    assert not await children.advance(e.settings, Model())
    if mode == "pause":
        await command(e, wid, "resume")
        assert not await children.advance(e.settings, Model())
    assert (await attempt(e, wid))["state"] == "cancelled"


async def test_extra_question_does_not_take_away_the_last_report(logged_in):
    e = logged_in
    wid, _, aid = await start(e, budget=5)
    await child(e, "return", "最后的答复")
    before = await decide(e, "follow_up", target=aid, text="想继续核对")
    assert "最后的答复" in str(before["委派"])
    row = await attempt(e, wid)
    assert row["state"] == "returned" and row["receipt"]["report"] == "最后的答复"
    assert not await children.advance(e.settings, Model())


async def test_continue_same_assignment_after_four_calls_and_stop_at_parent_limit(logged_in):
    e = logged_in
    # Three parent decisions prepare the assignment. Four child calls, one
    # follow-up and one final child call spend the six remaining shares.
    wid, _, aid = await start(e, budget=9)
    for text in ["槐树", "柳树", "树"]:
        await child(e, "check", text)
    await child(e, "return", "第一次答复")
    before = await decide(e, "follow_up", target=aid, text="想继续核对")
    assert "follow_up" in before["动作"]
    last = await child(e, "return", "核对后确认是槐树")
    assert last["remaining"] == 0 and "第一次答复" in str(last["exchanges"])
    row = await attempt(e, wid)
    assert row["id"] == aid and row["receipt"]["report"] == "核对后确认是槐树"
    assert (await get(e, wid))["spent"] == 9
    assert not await children.advance(e.settings, Model())


async def test_another_child_spends_the_last_call_during_follow_up_decision(logged_in):
    e = logged_in
    wid, ref, aid = await start(e, budget=7)
    await child(e, "return", "先完成的报告")
    await decide(e, "delegate", runner="internal", text="另做标点核对", ref=ref)

    async def after_snapshot():
        last = await child(e, "return", "标点已经核对")
        assert last["remaining"] == 0
        return dict(action="follow_up", target=aid, text="请补上原句")

    parent = Model(after_snapshot)
    assert await advance(e.settings, parent)
    assert "follow_up" in parent.inputs[0]["动作"]
    async with session_scope() as db:
        original = await db.get_one(WorkAttempt, aid)
        assert original.state == "returned" and original.receipt["report"] == "先完成的报告"
    assert (await get(e, wid))["spent"] == 7
    assert not await children.advance(e.settings, Model())


async def test_pending_child_cannot_call_after_spending_parent_budget(logged_in):
    e = logged_in
    wid, _, aid = await start(e, budget=5)
    for remaining, term in ((1, "全文"), (0, "原文")):
        assert (await child(e, "check", term))["remaining"] == remaining
    model = Model(dict(action="return", text="不应调用"))
    assert not await children.advance(e.settings, model)
    assert not model.inputs
    async with session_scope() as db:
        job = await db.get_one(WorkAttempt, aid)
        assert job.state == "budget" and job.package["calls"] == 2
    assert (await get(e, wid))["spent"] == 5


async def test_read_back_the_first_adopted_report_after_the_visible_page_fills(logged_in):
    e = logged_in
    await configure(e, internal=True, budget=80)
    wid = (await post(e, dict(objective="核对年鉴")))["id"]
    for i in range(10):
        await decide(e, "delegate", runner="internal", text=f"核对第{i}段")
        await child(e, "return", f"意见专用字({i})")
        aid = next(
            x["id"]
            for x in (await get(e, wid))["attempts"]
            if x["runner"] == "internal" and x["state"] == "returned"
        )
        if i == 0:
            first = aid
        await decide(e, "review", target=aid, accept=True, note=f"对照了第{i}段")
    await command(e, wid, "pause")
    await command(e, wid, "resume")
    compact = await decide(e, "read_report", target=first)
    assert "read_report" in compact["动作"]
    assert first in str(compact["委派"]) and "意见专用字(0)" not in str(compact["委派"])
    view = await decide(e, "write", text="节选")
    assert "意见专用字(0)" in str(view["委派"]) and "对照了第0段" in str(view["委派"])
    assert "意见专用字(1)" not in str(view["委派"])
    assert [x["kind"] for x in await get(e, wid, "/events")].count("read_report") == 1


async def test_visible_sibling_does_not_let_parent_adopt_an_unseen_answer(logged_in):
    e = logged_in
    wid, ref, first = await start(e)
    await child(e, "return", "先回来的草稿核对")
    await decide(e, "delegate", runner="internal", text="另做标点核对")
    second = next(x["id"] for x in (await get(e, wid))["attempts"] if x["state"] == "prepared")

    async def after_snapshot():
        unseen = await child(e, "return", "标点已经核对")
        assert "先回来的" not in str(unseen)
        return dict(action="review", target=second, accept=True, note="还没看过")

    parent = Model(after_snapshot)
    assert await advance(e.settings, parent)
    assert "review" in parent.inputs[0]["动作"] and "标点已经核对" not in str(parent.inputs)
    assert [x["state"] for x in (await get(e, wid))["attempts"] if x["id"] in {first, second}] == [
        "returned",
        "returned",
    ]
    await decide(e, "follow_up", target=first, text="再查一次树名")
    answer = await child(e, "return", "确实是槐树")
    assert "再查一次树名" in str(answer) and "标点已经核对" not in str(answer)
    assert (await attempt(e, wid))["state"] == "returned"


async def test_only_an_internal_response_can_continue_in_the_same_assignment(
    logged_in, monkeypatch
):
    from tests.unit.test_agent_runners import install

    install(monkeypatch, "codex", "completed")
    e = logged_in
    await configure(e, internal=True, runners=["codex"])
    wid = (await post(e, dict(objective="夜车")))["id"]
    await decide(e, "delegate", runner="codex", text="sample 核对")
    aid = next(x["id"] for x in (await get(e, wid))["attempts"] if x["runner"] == "codex")
    await command(e, wid, "approve", target=aid)
    assert await children.advance(e.settings, Model())
    await decide(e, "delegate", runner="internal", text="另一次核对")
    await child(e, "return", "已核对")
    view = await decide(e, "follow_up", target=aid, text="请说明一下")
    assert "follow_up" in view["动作"]
    assert "可继续对话" not in next(row for row in view["委派"] if row["id"] == aid)
    row = next(x for x in (await get(e, wid))["attempts"] if x["id"] == aid)
    assert row["state"] == "returned" and "report" in row["receipt"]
    assert not await children.advance(e.settings, Model())


async def test_same_assistant_after_worker_restarts_keeps_only_the_authorized_history(logged_in):
    import asyncio
    import json
    import sys

    from tests.integration.test_work_restart import _config, _environment

    e = logged_in
    wid, ref, aid = await start(e)
    await child(e, "return", "第一次报告")
    await decide(e, "follow_up", target=aid, text="请只补充出处")
    cfg = _config(e)
    script = """import asyncio,json,sys
from ling.infra.db import dispose_engine,init_engine
from ling.kernel.work import children
from tests.integration.test_work import Model
from tests.integration.test_work_restart import _settings
async def run():
    settings=_settings(json.load(sys.stdin))
    init_engine(settings)
    try:
        model=Model(dict(action='return',text='改过的报告'))
        assert await children.advance(settings,model)
        assert '第一次报告' in str(model.inputs)
        assert '请只补充出处' in str(model.inputs)
        assert '私人日记' not in str(model.inputs)
        assert '完整故事' not in str(model.inputs)
        assert model.inputs[0]['remaining']==32-6
    finally:
        await dispose_engine()
asyncio.run(run())"""
    proc = await asyncio.create_subprocess_exec(
        sys.executable,
        "-c",
        script,
        env=_environment(cfg),
        stdin=asyncio.subprocess.PIPE,
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.PIPE,
    )
    try:
        _, err = await asyncio.wait_for(proc.communicate(json.dumps(cfg).encode()), 30)
        assert proc.returncode == 0, err.decode()[-1000:]
    finally:
        if proc.returncode is None:
            proc.kill()
            await proc.wait()
    rows = [x for x in (await get(e, wid))["attempts"] if x["runner"] == "internal"]
    assert len(rows) == 1 and rows[0]["id"] == aid and rows[0]["receipt"]["report"] == "改过的报告"
    view = await decide(e, "review", target=aid, accept=True, note="出处已核对")
    assert "改过的报告" in str(view["委派"]) and "第一次报告" not in str(view["委派"])


@pytest.mark.parametrize("during", [False, True])
async def test_newly_published_model_settings_are_used_for_another_answer(logged_in, during):
    from tests.integration import test_tools_turn_wiring as wiring

    e = logged_in
    wid, ref, aid = await start(e)
    await child(e, "return", "初次结果")
    await decide(e, "follow_up", target=aid, text="再核对")

    async def publish():
        await wiring._bind_model(e, enabled=True, kind="local")

    if not during:
        await publish()

    async def answer():
        if during:
            await publish()
        return {"action": "return", "text": "已从新路由看到"}

    revisions = []

    class Capture(Model):
        async def stream(self, config, **kwargs):
            revisions.append(config.revision)
            async for item in super().stream(config, **kwargs):
                yield item

    assert await children.advance(e.settings, Capture(answer))
    async with session_scope() as db:
        current = await children.config(db, e.settings)
        assert (revisions == [current.revision]) == (not during)
    row = await attempt(e, wid)
    assert row["state"] == ("discarded" if during else "returned")
    view = await decide(e, "ask", text="是否核对？")
    assert ("已从新路由看到" in str(view)) == (not during)


async def test_forget_after_follow_up_will_clear_history_too(logged_in):
    e = logged_in
    wid, ref, aid = await start(e)
    await child(e, "return", "待遗忘第一次报告")
    await decide(e, "follow_up", target=aid, text="待遗忘的问题")
    await child(e, "return", "待遗忘第二次报告")
    await decide(e, "review", target=aid, accept=True, note="独立核对")
    await command(e, wid, "forget")
    async with session_scope() as db:
        a = await db.get(WorkAttempt, aid)
        assert a is None or "待遗忘" not in str([a.package, a.receipt])
        evs = list(await db.scalars(select(WorkEvent).where(WorkEvent.work_id == wid)))
        assert "待遗忘" not in str([e.data for e in evs])
