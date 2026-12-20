"""An additional receipt obligation is distinct from permission to try, and from delivery."""

from datetime import timedelta

import pytest
from sqlalchemy import select

from ling.infra.db import session_scope
from ling.infra.models import DesktopTaskRow, WorkEvent, utcnow
from ling.kernel.work import calls, delivery
from tests.integration import test_desktop_tasks as desktop
from tests.integration import test_media_read_jobs as video
from tests.integration.test_desktop_tasks import linked as linked
from tests.integration.test_media_video_persistence import Viewer, seed_clip
from tests.integration.test_work import Model, advance, command, configure, get, post
from tests.integration.test_work_branches import decide
from tests.integration.test_work_notepad import NOTE
from tests.integration.test_work_terms import messages
from tests.integration.test_work_tools import invoke


async def agreement(e, *, required=True, send="deliver", job="notepad:paired"):
    await configure(e, background_tools=["desktop"])
    win = await video._session(e)
    req = dict(objective="记录车站", job=job, window_id=win, delivery=send)
    item = await post(e, dict(req, require_job=required))
    if not required:
        assert (await post(e, req))["id"] == item["id"]
    await post(e, dict(req, require_job=not required), code=409)
    return item["id"], win


async def write_note(e, wid, companion, *, match=True):
    await decide(e, "write", text=NOTE)
    ref = (await get(e, wid))["latest"]
    await decide(e, "invoke", tool="desktop.write", args={"ref": ref})
    detail = await get(e, wid)
    aid = next(a["id"] for a in detail["attempts"] if a["state"] == "approval")
    await command(e, wid, "approve_tool", target=aid)
    assert await calls.dispatch(e.settings)
    assert not (await get(e, wid))["job_check"]["passed"]
    if match:
        runner = desktop.DesktopCompanion(companion, desktop.TestEditor())
        await runner.tick()
        await runner.tick()
    else:
        task = await desktop._claim(companion)
        for step in ("opened", "written"):
            assert await desktop._report(companion, task, step)
        await desktop._report(companion, task, "verified", readback="另一份稿")
    future = utcnow() + timedelta(seconds=8)
    assert await calls.dispatch(e.settings, clock=lambda: future)
    return aid, ref, future


@pytest.mark.parametrize("required", [True, False])
async def test_receipt_is_an_independent_term(logged_in, linked, required):
    e = logged_in
    wid, win = await agreement(e, required=required)
    await decide(e, "write", text=NOTE)
    ref = (await get(e, wid))["latest"]
    view = await decide(e, "submit", ref=ref, note="只保存了文字", explanation="自行免除写入")
    assert view["作业验收"] == dict(kind="notepad", required=required, passed=False)
    if required:
        assert not await delivery.dispatch(e.settings)
        assert await messages(win) == []
        assert (await get(e, wid))["state"] == "ready"
        await command(e, wid, "revise", text="保留原约定但改写")
        assert (await get(e, wid))["job_check"]["required"]
        await command(e, wid, "revise", text="只写文字", require_job=False)
        await decide(e, "write", text=NOTE)
        ref = (await get(e, wid))["latest"]
        await decide(e, "submit", ref=ref, note="按修改后约定收尾")
        # A change to the required job creates a new version, including its delivery grant.
        assert (await get(e, wid))["delivery"]["state"] == "permission"
        assert not await delivery.dispatch(e.settings) and not await messages(win)
        await command(e, wid, "allow_delivery", text="deliver")
    assert await delivery.dispatch(e.settings)
    assert await messages(win) == [NOTE]


@pytest.mark.parametrize(
    "case", ["verified", "mismatch", "changed", "before_send", "before_submit"]
)
async def test_only_verified_current_notepad_text_proves_the_write(logged_in, linked, case):
    e = logged_in
    _, companion = linked
    wid, win = await agreement(e)
    aid, ref, future = await write_note(e, wid, companion, match=case != "mismatch")

    async def lose_proof():
        async with session_scope() as db:
            task = await db.get(DesktopTaskRow, (e.settings.actor_id, aid))
            assert task.step == "verified"
            task.text = "回执属于另一篇作品"

    if case == "changed":
        assert await advance(
            e.settings, Model(dict(action="write", text="第二稿")), clock=lambda: future
        )
        ref = (await get(e, wid))["latest"]
    if case == "before_submit":
        await lose_proof()
    submit = Model(dict(action="submit", ref=ref, note="我看过了"))
    assert await advance(e.settings, submit, clock=lambda: future)
    accepted = case in {"verified", "before_send"}
    assert submit.inputs[0]["作业验收"] == dict(kind="notepad", required=True, passed=accepted)
    assert ((await get(e, wid))["state"] == "delivering") is accepted
    if case == "before_send":
        await lose_proof()
    assert await delivery.dispatch(e.settings, clock=lambda: future) is accepted
    assert await messages(win) == ([NOTE] if case == "verified" else [])
    if accepted:
        async with session_scope() as db:
            proof = (
                await db.scalars(
                    select(WorkEvent).where(WorkEvent.work_id == wid, WorkEvent.kind == "verified")
                )
            ).one()
            assert proof.data["job"] == {"kind": "notepad", "ref": aid}
    if case == "before_send":
        assert (await get(e, wid))["delivery"]["state"] == "blocked"


async def test_require_job_needs_selection_and_authenticated_revision(logged_in):
    e = logged_in
    await post(e, dict(objective="无关联", require_job=True), code=422)
    await post(e, dict(objective="类型无效", require_job="false"), code=422)
    item = await post(e, dict(objective="普通委托"))
    for action in ("pause", "revise"):
        await post(
            e,
            dict(action=action, expected=item["version"], require_job=True, text="修改"),
            key=action,
            path=f"/{item['id']}/commands",
            code=409,
        )


async def test_required_selected_video_needs_returned_description(logged_in, monkeypatch):
    from ling import worker
    from tests.integration.test_tools_turn_wiring import _bind_model

    e = logged_in
    await _bind_model(e, enabled=True, kind="local", video_profile=True)
    viewer = Viewer()
    win, eid = await seed_clip(e, monkeypatch, viewer)
    await configure(e, background_tools=["video"])
    wid = (
        await post(
            e, dict(objective="据此整理", window_id=win, job="video:" + eid, require_job=True)
        )
    )["id"]
    await decide(e, "write", text="尚未读取")
    ref = (await get(e, wid))["latest"]
    await decide(e, "submit", ref=ref, note="想提前收工")
    assert (await get(e, wid))["state"] == "ready"
    assert await advance(e.settings, Model(invoke("media.watch_video")))
    item = await get(e, wid)
    aid = next(a["id"] for a in item["attempts"] if a["state"] == "approval")
    await command(e, wid, "approve_tool", target=aid)
    assert await calls.dispatch(e.settings)
    await worker.handle_media_video_read({"call_id": aid})
    later = utcnow() + timedelta(seconds=5)
    assert await calls.dispatch(e.settings, clock=lambda: later)
    model = Model(dict(action="write", text="一片蓝色"))
    assert await advance(e.settings, model, clock=lambda: later)
    assert model.inputs[0]["作业验收"] == dict(kind="video", required=True, passed=True)
    item = await get(e, wid)
    done = Model(dict(action="submit", ref=item["latest"], note="对照取样"))
    assert await advance(e.settings, done, clock=lambda: later)
    assert (await get(e, wid))["state"] == "completed" and len(viewer.calls) == 1


@pytest.mark.parametrize("cancelled", [True, False])
async def test_old_job_condition_never_queues_a_new_job(logged_in, linked, cancelled):
    e = logged_in
    owner, companion = linked
    manual = await desktop._queue(owner)
    wid, win = await agreement(e, job="desktop:" + manual["id"])
    if cancelled:
        async with session_scope() as db:
            job = await db.get(DesktopTaskRow, (e.settings.actor_id, manual["id"]))
            job.state = "cancelled"
    else:
        runner = desktop.DesktopCompanion(companion, desktop.TestEditor())
        await runner.tick()
        await runner.tick()
    await decide(e, "write", text="测试结论")
    item = await get(e, wid)
    assert item["job_check"] == dict(kind="desktop", required=True, passed=not cancelled)
    await decide(e, "submit", ref=item["latest"], note="已看回执")
    assert await delivery.dispatch(e.settings) is not cancelled
    assert await messages(win) == ([] if cancelled else ["测试结论"])
    async with session_scope() as db:
        (job,) = list(await db.scalars(select(DesktopTaskRow)))
        assert job.id == manual["id"]


@pytest.mark.parametrize("remove", ["approval", "receipt", "activity"])
async def test_accepted_job_needs_authorized_and_observed_evidence(logged_in, linked, remove):
    from ling.infra.models import WorkAttempt

    e = logged_in
    _, companion = linked
    wid, win = await agreement(e)
    aid, ref, future = await write_note(e, wid, companion)
    assert (await get(e, wid))["job_check"]["passed"]
    async with session_scope() as db:
        call = await db.get(WorkAttempt, aid)
        if remove == "approval":
            call.package = {k: v for k, v in call.package.items() if k != "approved"}
        elif remove == "receipt":
            call.receipt = {**call.receipt, "refs": [ref + 1]}
        else:
            event = await db.scalar(
                select(WorkEvent).where(WorkEvent.work_id == wid, WorkEvent.kind == "tool_result")
            )
            event.activity_id = None
    assert not (await get(e, wid))["job_check"]["passed"]
    assert await advance(
        e.settings, Model(dict(action="submit", ref=ref, note="已完成")), clock=lambda: future
    )
    assert not await delivery.dispatch(e.settings, clock=lambda: future)
    assert await messages(win) == []


@pytest.mark.parametrize("when", ["thinking", "renegotiate", "before_submit", "unchanged"])
async def test_if_evidence_changes_the_old_decision_loses_effect(logged_in, linked, when):
    e = logged_in
    _, companion = linked
    wid, win = await agreement(e)
    aid, ref, future = await write_note(e, wid, companion)

    async def change():
        async with session_scope() as db:
            task = await db.get(DesktopTaskRow, (e.settings.actor_id, aid))
            task.text = "不匹配"
        return dict(action="write", text="凭已验证的回执直接写结论")

    if when == "thinking":
        model = Model(change)
        assert await advance(e.settings, model, clock=lambda: future)
        assert model.inputs[0]["作业验收"]["passed"]
        assert (await get(e, wid))["latest"] == ref
        assert (await get(e, wid, "/events"))[-1]["kind"] == "outdated"
    else:
        # advance() also reports progress when the model's submission is rejected.
        # Distinguish an unfinished draft from a verified one that lost its proof.
        if when == "before_submit":
            await change()
        done = Model(dict(action="submit", ref=ref, note="核对过"))
        assert await advance(e.settings, done, clock=lambda: future)
        verified = when != "before_submit"
        assert done.inputs[0]["作业验收"]["passed"] is verified
        submitted = await get(e, wid)
        events = await get(e, wid, "/events")
        assert events[-1]["kind"] == ("verified" if verified else "invalid"), events[-1]
        assert submitted["state"] == ("delivering" if verified else "ready")
        if when == "renegotiate":
            await change()
        await command(e, wid, "cancel_notice")
        item = await get(e, wid)
        assert item["state"] == "negotiation"
        assert item["job_check"]["passed"] is (when == "unchanged")
        await post(
            e,
            dict(action="change_delivery", expected=item["version"], delivery="none"),
            path=f"/{wid}/commands",
            key="revise-mode",
            code=409 if when == "renegotiate" else 200,
        )
        result = await get(e, wid)
        if when == "renegotiate":
            assert result["state"] == "negotiation"
            assert result["version"] == item["version"]
            assert result["delivery"] == item["delivery"]
        else:
            assert result["state"] == ("completed" if verified else "ready")
            assert result["delivery"]["mode"] == "none"
    assert not await delivery.dispatch(e.settings, clock=lambda: future)
    assert await messages(win) == []
