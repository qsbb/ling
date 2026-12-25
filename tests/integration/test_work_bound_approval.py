"""The binding, proposed payload, owner decision, launch and review have separate evidence."""

import json

import pytest
from sqlalchemy import select

from ling.capabilities import agent_runners
from ling.domains.work.service import digest
from ling.infra.db import session_scope
from ling.infra.models import WorkAttempt, WorkEvent
from ling.kernel.work import children
from tests.integration.test_work import Model, command, configure, get, post
from tests.integration.test_work_branches import decide
from tests.unit.test_agent_runners import install

TASK = "sample 查看船名"
TEXT = "核对摘录里的白帆号"
OTHER = "另一本手册的彩云号"


async def offer(e, monkeypatch):
    spec = install(monkeypatch, "codex", "completed")
    monkeypatch.setenv("LING_WORK_RUNNERS", json.dumps({"codex": spec.model_dump(mode="json")}))
    calls = []
    actual = agent_runners.execute

    async def logged(name, config, emit, request):
        calls.append((name, request.task, request.material))
        return await actual(name, config, emit, request)

    monkeypatch.setattr(agent_runners, "execute", logged)
    await configure(e, runners=["codex"])
    wid = (await post(e, dict(objective="选用白帆号的资料", material="不供外送的底稿")))["id"]
    await decide(e, "write", text=OTHER)
    earlier = (await get(e, wid))["latest"]
    await decide(e, "write", text=TEXT)
    current = (await get(e, wid))["latest"]
    await decide(e, "delegate", runner="codex", ref=current, text=TASK)
    child = next(a for a in (await get(e, wid))["attempts"] if a["runner"] == "codex")
    assert child["proposal"]["input"] == TEXT and child["proposal"]["task"] == TASK
    assert OTHER not in str(child) and "不供外送" not in str(child)
    assert not calls
    return wid, child["id"], earlier, spec, calls


async def decide_grant(e, wid, job, ok):
    before = await get(e, wid)
    details = next(item for item in before["attempts"] if item["id"] == job)
    body = dict(action="approve", target=job, expected=before["version"])
    for _ in range(2):
        await post(
            e, body, path=f"/{wid}/commands", key="owner-approve-once", code=200 if ok else 409
        )
    assert bool(details["proposal"]) == ok
    assert sum(x["kind"] == "approve" for x in await get(e, wid, "/events")) == int(ok)


async def change(wid, job, earlier, what):
    async with session_scope() as db:
        a = await db.get(WorkAttempt, job)
        if what == "task":
            task = "sample 改为另一件事"
            a.package = {**a.package, "task": task, "task_digest": digest(task)}
        elif what == "material":
            a.package = {**a.package, "ref": earlier, "base": digest(OTHER), "input": OTHER}
        elif what in {"delegate", "approve"}:
            event = await db.scalar(
                select(WorkEvent).where(WorkEvent.work_id == wid, WorkEvent.kind == what)
            )
            assert event.data["target"] == job
            event.data = {**event.data, "target": "someone-else"}
        elif what == "lost":
            event = await db.scalar(
                select(WorkEvent).where(WorkEvent.work_id == wid, WorkEvent.kind == "approve")
            )
            await db.delete(event)


@pytest.mark.parametrize(
    "scope", ["local", "api-only", "worker-only", "changed", "revision", "withdrawn"]
)
async def test_approval_rechecks_origin_even_when_only_the_worker_can_execute(
    logged_in, monkeypatch, scope
):
    e = logged_in
    wid, job, _, spec, calls = await offer(e, monkeypatch)
    resolve = agent_runners.binding
    if scope in {"api-only", "worker-only", "changed"}:
        monkeypatch.setattr(agent_runners, "binding", lambda name: None)
    if scope == "changed":
        monkeypatch.setenv(
            "LING_WORK_RUNNERS",
            json.dumps({"codex": {**spec.model_dump(mode="json"), "provider": "different"}}),
        )
    if scope == "worker-only":
        monkeypatch.delenv("LING_WORK_RUNNERS")
    if scope == "revision":
        await configure(e, runners=["codex"], budget=40)
    if scope == "withdrawn":
        await command(e, wid, "withdraw")
    permitted = scope in {"local", "api-only"}
    await decide_grant(e, wid, job, permitted)
    monkeypatch.setattr(agent_runners, "binding", resolve)
    if not permitted:
        await command(e, wid, "stop_child", target=job)
    assert await children.advance(e.settings, Model()) == permitted
    assert calls == ([("codex", TASK, TEXT)] if permitted else [])
    if scope == "api-only":
        monkeypatch.setattr(agent_runners, "binding", lambda name: None)
        report = next(a for a in (await get(e, wid))["attempts"] if a["id"] == job)
        assert report["receipt"]["report"] == "report"


@pytest.mark.parametrize(
    "stage,what",
    [
        (stage, what)
        for stage in ("offer", "approved", "returned", "accepted")
        for what in ("unchanged", "task", "material", "delegate", "approve", "lost")
        if not (stage == "offer" and what in {"approve", "lost"})
    ],
)
async def test_material_cannot_be_swapped_even_for_another_valid_draft(
    logged_in, monkeypatch, stage, what
):
    e = logged_in
    wid, job, earlier, _, calls = await offer(e, monkeypatch)
    ok = what == "unchanged"
    if stage == "offer":
        await change(wid, job, earlier, what)
    await decide_grant(e, wid, job, stage != "offer" or ok)
    if stage == "approved":
        await change(wid, job, earlier, what)
    delivered = stage in {"returned", "accepted"} or ok
    assert await children.advance(e.settings, Model()) == delivered
    assert calls == ([("codex", TASK, TEXT)] if delivered else [])
    if stage in {"returned", "accepted"}:
        if stage == "accepted":
            await decide(e, "review", target=job, accept=True, note="核验船名")
        await change(wid, job, earlier, what)
        entry = await get(e, wid)
        if stage == "accepted" and not ok:
            assert entry["sources_changed"] and not entry["attempts"]
            await command(e, wid, "refresh")
        else:
            details = next(a for a in entry["attempts"] if a["id"] == job)
            assert bool(details["receipt"].get("report")) == ok
        view = await decide(e, "ask", text="下一步查什么？")
        assert ("report" in str(view["委派"])) == ok
    else:
        if stage == "offer" and not ok:
            await command(e, wid, "stop_child", target=job)
        assert (await get(e, wid, f"/artifacts/{earlier}"))["body"] == OTHER
    assert not await children.advance(e.settings, Model())


@pytest.mark.parametrize(
    "issue", ["same", "captured", "declared", "runtime-off", "stored", "lost", "late"]
)
async def test_worker_rechecks_captured_input_immediately_before_dispatch(
    logged_in, monkeypatch, issue
):
    from ling.infra.models import utcnow
    from ling.kernel.work import external

    e = logged_in
    wid, job, earlier, spec, calls = await offer(e, monkeypatch)
    await decide_grant(e, wid, job, True)
    claimed, attempt, _, _ = await children.reserve(e.settings, utcnow())
    assert claimed == wid and attempt.id == job and attempt.state == "active"
    if issue == "captured":
        attempt.package = {**attempt.package, "ref": earlier, "input": OTHER, "base": digest(OTHER)}
    if issue == "declared":
        # A stale runner was resolved. A fresh lookup still returns the approved one.
        actual = agent_runners.binding
        first = True

        def old_spec(name):
            nonlocal first
            if first:
                first = False
                return spec.model_copy(update={"provider": "previous"})
            return actual(name)

        monkeypatch.setattr(agent_runners, "binding", old_spec)
    if issue == "runtime-off":
        monkeypatch.setattr(agent_runners, "binding", lambda name: None)
    if issue == "stored":
        await change(wid, job, earlier, "material")
    if issue == "lost":
        await change(wid, job, earlier, "lost")
    if issue == "late":
        execute = agent_runners.execute

        async def late(*args):
            result = await execute(*args)
            await change(wid, job, earlier, "lost")
            return result

        monkeypatch.setattr(agent_runners, "execute", late)
    await external.perform(e.settings, wid, attempt)
    assert calls == ([("codex", TASK, TEXT)] if issue in {"same", "late"} else [])
    entry = next(a for a in (await get(e, wid))["attempts"] if a["id"] == job)
    expected = {"same": "returned", "late": "discarded"}.get(issue, "cancelled")
    assert entry["state"] == expected
    assert bool(entry["receipt"].get("report")) == (issue == "same")
    assert not await children.advance(e.settings, Model())


@pytest.mark.parametrize("issue", ["same", "extended", "expired", "legacy", "emergency"])
async def test_owner_cannot_revive_an_old_or_expired_offer(logged_in, monkeypatch, issue):
    from datetime import timedelta

    from ling.infra.models import utcnow
    from ling.kernel.work import boundaries

    e = logged_in
    wid, job, _, _, calls = await offer(e, monkeypatch)
    if issue == "emergency":
        monkeypatch.setattr(boundaries, "permit", lambda *_: None)
    async with session_scope() as db:
        a = await db.get(WorkAttempt, job)
        if issue == "expired":
            a.expires_at = utcnow() - timedelta(seconds=1)
        if issue == "extended":
            a.expires_at += timedelta(hours=1)
        if issue == "legacy":
            a.package = {
                k: v for k, v in a.package.items() if k not in {"offer_event", "offer_until"}
            }
    await decide_grant(e, wid, job, issue == "same")
    if issue != "same":
        await command(e, wid, "stop_child", target=job)
    assert await children.advance(e.settings, Model()) == (issue == "same")
    assert calls == ([("codex", TASK, TEXT)] if issue == "same" else [])
