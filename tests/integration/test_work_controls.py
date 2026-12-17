from ling.kernel.work import children, delivery
from tests.integration.test_work import Model, advance, command, configure, get, post
from tests.unit.test_agent_runners import install


async def propose(env, monkeypatch, *, mode="completed", step=None):
    install(monkeypatch, "codex", mode)
    await configure(env, runners=["codex"])
    wid = (await post(env, dict(objective="sample")))["id"]
    if step:
        await advance(
            env.settings, Model(dict(action="plan", steps=[dict(name=step, task="制作网页")]))
        )
    await advance(
        env.settings, Model(dict(action="delegate", runner="codex", text="sample", step=step))
    )
    child = next(a for a in (await get(env, wid))["attempts"] if a["runner"] == "codex")
    await command(env, wid, "approve", target=child["id"])
    return wid


async def test_late_answer_after_withdraw(logged_in, monkeypatch):
    e = logged_in
    wid = await propose(e, monkeypatch)
    assert await children.advance(e.settings, Model())

    async def lose():
        await command(e, wid, "withdraw")
        return dict(action="write", text="依赖已撤回报告 report")

    m = Model(lose)
    await advance(e.settings, m)
    assert "report" in str(m.inputs)
    state = await get(e, wid)
    assert state["latest"] is None and state["state"] == "ready"
    followup = Model(dict(action="write", text="独立创作"))
    assert await advance(e.settings, followup)
    assert "report" not in str(followup.inputs)
    assert (await get(e, wid))["latest"]


async def test_replan_before_dispatch(logged_in, monkeypatch):
    e = logged_in
    wid = await propose(e, monkeypatch, step="web")
    await advance(
        e.settings, Model(dict(action="plan", steps=[dict(name="text", task="只做文字")]))
    )
    assert (await get(e, wid))["plan"][0]["name"] == "text"
    await children.advance(e.settings, Model())
    a = next(a for a in (await get(e, wid))["attempts"] if a["runner"] == "codex")
    assert a["state"] == "cancelled" and not a["receipt"]


async def test_withdraw_waiting(logged_in, monkeypatch):
    e = logged_in
    wid = await propose(e, monkeypatch)
    await advance(e.settings, Model(dict(action="wait", condition="children")))
    assert (await get(e, wid))["state"] == "children"
    await command(e, wid, "withdraw")
    assert not await children.advance(e.settings, Model())
    state = await get(e, wid)
    assert state["state"] == "ready"


async def test_pause_queued_delivery(logged_in):
    e = logged_in
    win = (await e.client.post("/v1/sessions", json={"title": "原会话"})).json()["session_id"]
    wid = (await post(e, dict(objective="交稿", window_id=win, delivery="deliver")))["id"]

    async def make(text):
        await advance(e.settings, Model(dict(action="write", text=text)))
        ref = (await get(e, wid))["latest"]
        await advance(e.settings, Model(dict(action="submit", ref=ref, note="核对过了")))

    await make("原稿")
    assert (await get(e, wid))["state"] == "delivering"
    await command(e, wid, "pause")
    await delivery.dispatch(e.settings)
    await command(e, wid, "resume")
    await make("新稿")
    state = await get(e, wid)
    assert state["state"] == "delivering" and state["delivery"]["state"] == "queued"
    assert await delivery.dispatch(e.settings)
    state = await get(e, wid)
    assert state["state"] == "completed" and state["delivery"]["state"] == "delivered"
    assert not await delivery.dispatch(e.settings)


async def test_unknown_reissue(logged_in, monkeypatch):
    e = logged_in
    wid = await propose(e, monkeypatch, mode="lost")
    await children.advance(e.settings, Model())
    child = next(a for a in (await get(e, wid))["attempts"] if a["runner"] == "codex")
    assert child["state"] == "unknown"
    await advance(e.settings, Model(dict(action="delegate", runner="codex", text="sample")))
    jobs = [a for a in (await get(e, wid))["attempts"] if a["runner"] == "codex"]
    assert len(jobs) == 1


async def test_unrelated_replan_preserves_grant(logged_in, monkeypatch):
    e = logged_in
    wid = await propose(e, monkeypatch, step="web")
    await advance(
        e.settings,
        Model(
            dict(
                action="plan",
                steps=[dict(name="web", task="制作网页"), dict(name="more", task="校对题目")],
            )
        ),
    )
    assert await children.advance(e.settings, Model())
    job = next(a for a in (await get(e, wid))["attempts"] if a["runner"] == "codex")
    assert job["state"] == "returned" and job["receipt"]["report"]
