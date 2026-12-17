"""A paused reviewer can still tell who supplied a claim and whether it was adopted."""

import pytest
from sqlalchemy import select

from ling.domains.work.service import digest
from ling.infra.db import session_scope
from ling.infra.models import WorkAttempt, WorkEvent
from ling.kernel.work import children, delivery
from tests.integration.test_work import Model, advance, command, configure, get, post
from tests.integration.test_work_branches import decide
from tests.integration.test_work_terms import create, messages
from tests.unit.test_agent_runners import install


async def assignment(e, *, required=True, external=False):
    await configure(e, internal=True, runners=["codex"] if external else [])
    if external:
        wid = (await post(e, dict(objective="夜班电车")))["id"]
        win = None
    else:
        win, wid = await create(e, "deliver")
    nodes = [
        dict(name="text", task="初稿"),
        dict(name="audit", task="检阅", requires=["text"], required=required),
    ]
    await decide(e, "plan", steps=nodes)
    await decide(e, "write", step="text", text="电车停靠在终点")
    ref = (await get(e, wid))["latest"]
    await decide(
        e,
        "delegate",
        step="audit",
        runner="codex" if external else "internal",
        text="sample 核对终点",
        ref=ref,
    )
    job = next(
        a["id"] for a in (await get(e, wid))["attempts"] if a["runner"] in {"internal", "codex"}
    )
    if external:
        await command(e, wid, "approve", target=job)
    assert await children.advance(e.settings, Model(dict(action="return", text="终点名称无误")))
    view = await decide(e, "review", target=job, accept=True, note="已核对终点原文")
    assert ("report" if external else "终点名称无误") in str(view["委派"])
    return win, wid, ref, job


@pytest.mark.parametrize("change", ["pause", "unrelated", "answer", "off", "normal"])
async def test_accepted_report_and_review_remain_distinct_from_personal_activity(logged_in, change):
    e = logged_in
    win, wid, ref, job = await assignment(e)
    if change == "pause":
        await command(e, wid, "pause")
        await command(e, wid, "resume")
    if change == "unrelated":
        await command(e, wid, "withdraw")
    if change == "answer":
        await decide(e, "ask", text="要再改吗")
        await command(e, wid, "answer", text="不用", target=(await get(e, wid))["question_id"])
    if change == "off":
        await configure(e, internal=False)
    view = await decide(e, "submit", ref=ref, note="核对完成")
    assert view["已核验步骤"]["audit"]["ref"] == job
    assignment_view = next(a for a in view["委派"] if a["id"] == job)
    assert assignment_view["state"] == "accepted" and assignment_view["runner"] == "internal"
    assert "终点名称无误" in str(assignment_view)
    assert "已核对终点原文" in str(assignment_view)
    assert "待自行核对" not in str(assignment_view)
    if change == "off":
        assert "delegate" not in view["动作"]
    assert await delivery.dispatch(e.settings)
    assert await messages(win) == ["电车停靠在终点"]
    async with session_scope() as db:
        events = list(await db.scalars(select(WorkEvent).where(WorkEvent.work_id == wid)))
        assert [ev.kind for ev in events if ev.activity_id] == ["artifact"]
    detail = await get(e, wid)
    assert "已核对终点原文" in str(detail["attempts"])


async def change_evidence(job, kind):
    async with session_scope() as db:
        a = await db.get(WorkAttempt, job)
        if kind == "missing":
            await db.delete(a)
        elif kind == "content":
            a.receipt = {**a.receipt, "report": "未经核实的改动"}
        elif kind == "pair":
            a.receipt = {
                **a.receipt,
                "report": "未经核实的改动",
                "digest": digest("未经核实的改动"),
            }
        elif kind == "review":
            a.receipt = {**a.receipt, "review": "未经核实的改动"}
        elif kind == "state":
            a.state = "rejected"


@pytest.mark.parametrize("kind", ["missing", "content", "pair", "review", "state"])
@pytest.mark.parametrize("when", ["ready", "during", "queued"])
async def test_required_report_must_still_have_evidence_at_each_boundary(logged_in, kind, when):
    e = logged_in
    win, wid, ref, job = await assignment(e)

    async def submit():
        if when == "during":
            await change_evidence(job, kind)
        return dict(action="submit", ref=ref, note="核对完成")

    if when == "ready":
        await change_evidence(job, kind)
        assert "未经核实的改动" not in str(await get(e, wid))
    m = Model(submit)
    assert await advance(e.settings, m)
    if when == "ready":
        assert "未经核实的改动" not in str(m.inputs)
        assert set(m.inputs[0]["已核验步骤"]) == {"text"}
    if when == "queued":
        assert (await get(e, wid))["delivery"]["state"] == "queued"
        await change_evidence(job, kind)
    await delivery.dispatch(e.settings)
    item = await get(e, wid)
    assert item["state"] != "completed"
    assert not await messages(win)
    if when == "queued":
        assert item["delivery"]["state"] == "blocked"
        assert item["sources_changed"]
        await command(e, wid, "refresh")
    else:
        assert item["delivery"]["state"] != "queued"
    assert (await get(e, wid, f"/artifacts/{ref}"))["body"] == "电车停靠在终点"


@pytest.mark.parametrize("action", ["withdraw", "off", "pause"])
async def test_prior_external_review_cannot_outlive_its_permission(logged_in, monkeypatch, action):
    install(monkeypatch, "codex", "completed")
    e = logged_in
    _, wid, ref, job = await assignment(e, external=True)
    if action == "withdraw":
        await command(e, wid, "withdraw")
    elif action == "off":
        await configure(e, runners=[])
    else:
        await command(e, wid, "pause")
        await command(e, wid, "resume")
    view = await decide(e, "submit", ref=ref, note="核对完成")
    allowed = action == "pause"
    assert ("report" in str(view["委派"])) == allowed
    assert ("audit" in view["已核验步骤"]) == allowed
    assert ((await get(e, wid))["state"] == "completed") == allowed
    if not allowed:
        assert "已核对终点原文" not in str(view)
        await decide(e, "plan", steps=[dict(name="text", task="初稿")])
        await decide(e, "submit", ref=ref, note="我自行核对")
        assert (await get(e, wid))["state"] == "completed"


async def test_optional_missing_branch_does_not_block_an_independent_draft(logged_in):
    e = logged_in
    win, wid, ref, job = await assignment(e, required=False)
    await change_evidence(job, "missing")
    view = await decide(e, "submit", ref=ref, note="无需附页")
    assert set(view["已核验步骤"]) == {"text"}
    # Automatic source refresh keeps the independent draft but retires its old grant.
    current = await get(e, wid)
    assert current["latest"] == ref and current["delivery"]["state"] == "permission"
    assert not await delivery.dispatch(e.settings) and not await messages(win)
    await command(e, wid, "allow_delivery", text="deliver")
    assert await delivery.dispatch(e.settings)
    assert await messages(win) == ["电车停靠在终点"]


@pytest.mark.parametrize("branch", ["live", "withdrawn", "replanned"])
async def test_drafts_written_after_reading_a_report_retain_its_scope(
    logged_in, monkeypatch, branch
):
    install(monkeypatch, "codex", "completed")
    e = logged_in
    _, wid, ref, job = await assignment(e, external=True)
    plan = (await get(e, wid))["plan"]
    nodes = [*plan, dict(name="summary", task="整理报告")]
    await decide(e, "plan", steps=nodes)
    view = await decide(e, "write", step="summary", text="根据外部报告成稿", note="采用报告内容")
    assert "report" in str(view["委派"])
    last = (await get(e, wid))["latest"]
    assert last != ref
    if branch == "withdrawn":
        await command(e, wid, "withdraw")
        assert "采用报告内容" not in str(await get(e, wid))
    elif branch == "replanned":
        await decide(e, "plan", steps=[nodes[0], nodes[-1]])
    allowed = branch == "live"
    await get(e, wid, f"/artifacts/{last}", 200 if allowed else 404)
    actual = await decide(e, "ask", text="请补充")
    assert ("根据外部报告成稿" in str(actual)) == allowed
    assert ("report" in str(actual["委派"])) == allowed
    if not allowed:
        assert actual["已读回的最新稿"]["ref"] == ref
        assert set(actual["已核验步骤"]) == {"text"}


@pytest.mark.parametrize("kind", ["content", "pair"])
async def test_corrupted_return_does_not_reach_the_reviewer(logged_in, kind):
    e = logged_in
    await configure(e, internal=True)
    wid = (await post(e, dict(objective="校对")))["id"]
    await decide(e, "delegate", runner="internal", text="检查")
    job = next(a["id"] for a in (await get(e, wid))["attempts"] if a["runner"] == "internal")
    assert await children.advance(e.settings, Model(dict(action="return", text="原始报告")))
    await change_evidence(job, kind)
    assert "未经核实的改动" not in str(await get(e, wid))
    view = await decide(e, "dismiss", target=job)
    assert "未经核实的改动" not in str(view)
    assert (
        next(a["state"] for a in (await get(e, wid))["attempts"] if a["runner"] == "internal")
        == "cancelled"
    )


@pytest.mark.parametrize("change", ["different", "identical"])
async def test_a_fresh_decision_can_fix_a_failed_step_but_echoing_a_plan_cannot(logged_in, change):
    e = logged_in
    wid = (await post(e, dict(objective="核对稿件")))["id"]
    node = dict(name="draft", task="写一段")
    await decide(e, "plan", steps=[node])
    await decide(e, "read", ref=999)
    assert (await get(e, wid))["state"] == "ready"
    await decide(e, "plan", steps=[node if change == "identical" else dict(node, task="先写开头")])
    item = await get(e, wid)
    assert item["state"] == ("review" if change == "identical" else "ready")
    if change == "different":
        await decide(e, "write", step="draft", text="一列火车")
        assert (await get(e, wid))["latest"]


@pytest.mark.parametrize("correction", ["same", "older_ref", "revision", "digest"])
async def test_queued_send_still_belongs_to_the_approved_result(logged_in, correction):
    from ling.infra.models import WorkRow

    e = logged_in
    win, wid = await create(e, "deliver")
    await decide(e, "write", text="草稿")
    first = (await get(e, wid))["latest"]
    await decide(e, "write", text="交付版")
    ref = (await get(e, wid))["latest"]
    await decide(e, "submit", ref=ref, note="核对交付版")
    async with session_scope() as db:
        w = await db.get(WorkRow, wid)
        a = await db.get(WorkAttempt, w.delivery["attempt"])
        if correction == "older_ref":
            a.package = {**a.package, "ref": first, "digest": digest("草稿")}
        elif correction == "revision":
            a.revision += 1
        elif correction == "digest":
            a.package = {**a.package, "digest": digest("草稿")}
    assert await delivery.dispatch(e.settings)
    assert await messages(win) == (["交付版"] if correction == "same" else [])
    assert (await get(e, wid))["delivery"]["state"] == (
        "delivered" if correction == "same" else "blocked"
    )


@pytest.mark.parametrize("changed", [True, False])
async def test_cycle_preview_still_needs_its_review(changed, logged_in):
    from ling.infra.models import utcnow

    e = logged_in
    await configure(e, internal=True)
    wid = (await post(e, dict(objective="每日读物", due=utcnow().isoformat(), interval_days=1)))[
        "id"
    ]
    await decide(e, "delegate", runner="internal", text="找灵感")
    job = next(a["id"] for a in (await get(e, wid))["attempts"] if a["runner"] == "internal")
    assert await children.advance(e.settings, Model(dict(action="return", text="春日")))
    await decide(e, "review", target=job, accept=True, note="适合作为标题")
    await decide(e, "write", text="春日故事")
    ref = (await get(e, wid))["latest"]
    await decide(e, "submit", ref=ref, note="题文相符")
    assert (await get(e, wid))["last_cycle"] == ref
    if changed:
        await change_evidence(job, "review")
    await get(e, wid, f"/artifacts/{ref}", 404 if changed else 200)
    assert (await get(e, wid))["last_cycle"] == (None if changed else ref)
