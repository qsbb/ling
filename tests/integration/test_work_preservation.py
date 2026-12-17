"""A correction must not erase independent evidence or silently adopt outdated results."""

from datetime import timedelta

import pytest
from sqlalchemy import select

from ling.domains.knowledge.service import KnowledgeService
from ling.infra.db import session_scope
from ling.infra.models import KnowledgeItem, SelfExperienceRow, WorkEvent, WorkRow, utcnow
from ling.kernel.work import delivery
from tests.integration.test_work import command, get, post
from tests.integration.test_work_branches import decide
from tests.integration.test_work_sources import correct
from tests.integration.test_work_terms import messages

PLAN = [
    dict(name="text", task="写故事"),
    dict(name="legend", task="核对图例"),
    dict(name="final", task="合并正文", requires=["text", "legend"]),
]


async def fact(title, claim):
    async with session_scope() as db:
        return (
            await KnowledgeService(db).add(
                topic=title, claim=claim, source_url="https://library.example.test/" + title
            )
        ).item_id


async def story(e, *, send=False, before_plan=False):
    win = (await e.client.post("/v1/sessions", json={"title": "夏天"})).json()["session_id"]
    wid = (
        await post(
            e,
            dict(
                objective="写一篇短文和一份图例",
                material="主角是橘猫",
                window_id=win,
                delivery="deliver" if send else "none",
            ),
        )
    )["id"]
    title = await fact("seashell", "第一站是沙滩")
    sign = await fact("station", "蓝站牌")
    if before_plan:
        await decide(e, "search", text="station")
    await decide(
        e, "plan", steps=[dict(PLAN[0], task="蓝站牌的故事"), *PLAN[1:]] if before_plan else PLAN
    )
    await decide(e, "search", text="seashell")
    view = await decide(e, "write", step="text", text="第一站是沙滩。", note="故事已写好")
    assert "第一站是沙滩" in str(view["上一步观察"]) and "蓝站牌" not in str(view["上一步观察"])
    text = (await get(e, wid))["latest"]
    await decide(e, "search", text="station")
    view = await decide(e, "write", step="legend", text="蓝站牌标着出口。", note="蓝站牌有图例")
    assert "蓝站牌" in str(view["上一步观察"])
    legend = (await get(e, wid))["latest"]
    await decide(e, "write", step="final", text="第一站是沙滩，蓝站牌标着出口。", note="蓝站牌终稿")
    last = (await get(e, wid))["latest"]
    assert text and text < legend < last
    return win, wid, title, sign, text, legend, last


@pytest.mark.parametrize(
    "change", ["legend", "both", "old_draft", "missing_inputs", "plan", "queued", "retired"]
)
async def test_only_proven_independent_versions_can_cross_a_correction(logged_in, change):
    e = logged_in
    win, wid, title, sign, text, legend, last = await story(
        e, send=change == "queued", before_plan=change == "plan"
    )
    old = await get(e, wid)
    original = await get(e, wid, f"/artifacts/{text}")
    if change == "queued":
        await decide(e, "submit", ref=last, note="整篇已核对")
        assert (await get(e, wid))["delivery"]["state"] == "queued"
    else:
        await decide(e, "ask", text="蓝站牌还需要配图吗")
    await correct(sign)
    if change in {"both", "old_draft", "missing_inputs", "retired"}:
        async with session_scope() as db:
            if change == "both":
                (await db.get(KnowledgeItem, title)).claim = "第一站是灯塔"
            elif change == "old_draft":
                initial = await db.get(WorkEvent, (wid, text))
                initial.data = {**initial.data, "body": "意外替换"}
            elif change == "retired":
                (await db.get(KnowledgeItem, title)).valid_until = utcnow() - timedelta(days=1)
            else:
                w = await db.get(WorkRow, wid)
                w.progress = {k: v for k, v in w.progress.items() if k != "evidence_inputs"}
    hidden = await get(e, wid)
    assert hidden["sources_changed"] and not hidden["latest"]
    await get(e, wid, f"/artifacts/{text}", 404)
    await command(e, wid, "refresh")
    refreshed = await get(e, wid)
    assert refreshed["revision"] > old["revision"] and not refreshed["sources_changed"]
    assert not refreshed["question"] and "蓝站牌" not in str(refreshed)
    keep = change in {"legend", "queued"}
    assert refreshed["latest"] == (text if keep else None)
    for ref in (legend, last):
        await get(e, wid, f"/artifacts/{ref}", 404)
    events = await get(e, wid, "/events")
    assert [ev["seq"] for ev in events if ev["readable"]] == ([text] if keep else [])
    if keep:
        assert (await get(e, wid, f"/artifacts/{text}")) == original
        assert "蓝站牌" not in str(events)
    else:
        await get(e, wid, f"/artifacts/{text}", 404)
    view = await decide(e, "search", text="station")
    assert "蓝站牌" not in str(view)
    assert set(view["已核验步骤"] or {}) == ({"text"} if keep else set())
    assert view["授权材料"] == "主角是橘猫"
    if not keep:
        return
    assert view["已读回的最新稿"]["body"] == "第一站是沙滩。"
    view = await decide(e, "submit", ref=text, note="试图跳过后续部分")
    assert "红站牌" in str(view["上一步观察"])
    assert (await get(e, wid))["state"] == "ready"
    assert not await delivery.dispatch(e.settings)
    await decide(e, "write", step="legend", text="红站牌标着入口。")
    await decide(e, "write", step="final", text="第一站是沙滩，红站牌标着入口。")
    new = (await get(e, wid))["latest"]
    await decide(e, "submit", ref=new, note="按已更正的图例合并")
    assert not await delivery.dispatch(e.settings)
    if change == "queued":
        assert (await get(e, wid))["state"] == "permission"
        await command(e, wid, "allow_delivery", text="deliver")
        assert await delivery.dispatch(e.settings)
        assert await messages(win) == ["第一站是沙滩，红站牌标着入口。"]
    assert (await get(e, wid))["state"] == "completed"
    async with session_scope() as db:
        activity = (await db.get(WorkEvent, (wid, text))).activity_id
        assert (
            await db.scalars(
                select(SelfExperienceRow).where(
                    SelfExperienceRow.dedupe_key == "activity:" + activity
                )
            )
        ).one()
        drafts = await db.scalars(
            select(WorkEvent).where(WorkEvent.work_id == wid, WorkEvent.kind == "artifact")
        )
        assert [ev.seq for ev in drafts if ev.data["body"] == "第一站是沙滩。"] == [text]


@pytest.mark.parametrize("invalid", ["fresh", "revision", "dependency", "new_source", "withdraw"])
async def test_no_recopied_steps_after_a_second_change(logged_in, invalid):
    e = logged_in
    _, wid, title, sign, text, _, _ = await story(e)
    await correct(sign)
    await command(e, wid, "refresh")
    assert (await get(e, wid))["latest"] == text
    if invalid == "revision":
        await command(e, wid, "revise", text="换成深秋的景象")
    elif invalid == "dependency":
        await decide(e, "plan", steps=PLAN[1:2])
        await decide(e, "plan", steps=PLAN)
    elif invalid == "new_source":
        await correct(title)
        await command(e, wid, "refresh")
    elif invalid == "withdraw":
        await command(e, wid, "withdraw")
        await decide(e, "search", text="station")
        async with session_scope() as db:
            (await db.get(KnowledgeItem, sign)).claim = "绿站牌"
        await command(e, wid, "refresh")
        assert (await get(e, wid))["external_blocked"]
    else:
        await decide(e, "search", text="station")
        await decide(e, "write", step="legend", text="红站牌")
        async with session_scope() as db:
            (await db.get(KnowledgeItem, sign)).claim = "绿站牌"
        await command(e, wid, "refresh")
    retained = invalid in {"fresh", "withdraw"}
    assert (await get(e, wid))["latest"] == (text if retained else None)
    await get(e, wid, f"/artifacts/{text}", 200 if retained else 404)
    actual = await decide(e, "search", text="station")
    assert ("第一站是沙滩" in str(actual)) == retained
    assert "蓝站牌" not in str(actual) and "红站牌" not in str(actual)


@pytest.mark.parametrize("phase", ["earlier", "later", "unproven"])
async def test_simple_draft_without_a_plan_uses_real_observation_order(logged_in, phase):
    e = logged_in
    wid = (await post(e, dict(objective="随手记")))["id"]
    sign = await fact("station", "蓝站牌")
    if phase == "earlier":
        await decide(e, "search", text="station")
    await decide(e, "write", text="散步的随手记")
    text = (await get(e, wid))["latest"]
    if phase != "earlier":
        await decide(e, "search", text="station")
    if phase == "unproven":
        async with session_scope() as db:
            ev = await db.get(WorkEvent, (wid, text))
            ev.activity_id = None
    await correct(sign)
    await command(e, wid, "refresh")
    view = await decide(e, "ask", text="再走一段吗")
    assert ("散步的随手记" in str(view)) == (phase == "later")
    assert "蓝站牌" not in str(view)
    await get(e, wid, f"/artifacts/{text}", 200 if phase == "later" else 404)


@pytest.mark.parametrize("loss", ["none", "root", "stamp", "plan"])
async def test_consecutive_drafts_need_their_whole_chain_of_proof(logged_in, loss):
    e = logged_in
    key = await fact("station", "蓝站牌")
    wid = (await post(e, dict(objective="随笔和修改")))["id"]
    steps = [
        dict(name="a", task="起稿"),
        dict(name="b", task="增补", requires=["a"]),
        dict(name="c", task="定稿", requires=["b"]),
    ]
    await decide(e, "plan", steps=list(reversed(steps)))
    for node in steps:
        await decide(e, "write", step=node["name"], text=node["task"] + "留存")
    await decide(e, "search", text="station")
    async with session_scope() as db:
        w = await db.get(WorkRow, wid)
        root = w.progress["done"]["a"]["ref"]
        if loss == "root":
            ev = await db.get(WorkEvent, (wid, root))
            ev.data = {**ev.data, "body": "改变的内容"}
        if loss == "stamp":
            stamps = w.progress["evidence_inputs"]
            w.progress = {**w.progress, "evidence_inputs": {**stamps, "a": stamps["b"]}}
        if loss == "plan":
            w.progress = {**w.progress, "plan": list(reversed(w.progress["plan"]))}
    await correct(key)
    await command(e, wid, "refresh")
    view = await decide(e, "ask", text="需要审稿吗")
    assert set(view["已核验步骤"] or {}) == ({"a", "b", "c"} if loss == "none" else set())
    assert ("定稿留存" in str(view)) == (loss == "none")
    assert sum(row["readable"] for row in await get(e, wid, "/events")) == (
        3 if loss == "none" else 0
    )


@pytest.mark.parametrize("earlier", [0, 1, 2])
@pytest.mark.parametrize("when", ["manual", "automatic"])
async def test_separate_free_drafts_survive_correction_in_original_order(logged_in, earlier, when):
    from tests.integration.test_work import Model, advance

    e = logged_in
    key = await fact("ferry", "改前船期")
    wid = (await post(e, dict(objective="渡口短篇")))["id"]
    refs = []
    for line in ["榕树下的雨。", "榕树下的雨，打湿了鞋。"][:earlier]:
        await decide(e, "write", text=line)
        ref = (await get(e, wid))["latest"]
        result = await get(e, wid, f"/artifacts/{ref}")
        assert set(result) == {"base", "body", "step", "digest"}
        refs.append((ref, result))
    await decide(e, "search", text="ferry")
    await decide(e, "write", text="改前船期的小说。", note="改前船期")
    stale = (await get(e, wid))["latest"]
    await decide(e, "ask", text="赶得上改前船期吗")
    await correct(key)
    if when == "manual":
        await command(e, wid, "refresh")
    model = Model(dict(action="search", text="ferry"))
    assert await advance(e.settings, model)
    view = model.inputs[0]
    assert "改前船期" not in str(view)
    expected = {"ref": refs[-1][0], **refs[-1][1]} if refs else None
    assert view["已读回的最新稿"] == expected
    assert [row["seq"] for row in await get(e, wid, "/events") if row["readable"]] == [
        r for r, _ in refs
    ]
    await get(e, wid, f"/artifacts/{stale}", 404)
    for ref, result in refs:
        assert await get(e, wid, f"/artifacts/{ref}") == result
    await decide(e, "write", text="下一船还没有到。")
    async with session_scope() as db:
        (await db.get(KnowledgeItem, key)).claim = "另一天"
    await command(e, wid, "refresh")
    assert (await get(e, wid))["latest"] == (refs[-1][0] if refs else None)
    if refs:
        await decide(e, "submit", ref=refs[-1][0], note="选择留下开头")
        assert (await get(e, wid))["state"] == "completed"
    async with session_scope() as db:
        writes = await db.scalars(
            select(WorkEvent).where(WorkEvent.work_id == wid, WorkEvent.kind == "artifact")
        )
        assert len({ev.activity_id for ev in writes}) == earlier + 2
