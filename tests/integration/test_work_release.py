"""An interrupted assistant remains an unknown effect even after local cleanup."""

import asyncio

import pytest

from ling.capabilities import agent_runners
from ling.infra.db import session_scope
from ling.infra.models import WorkAttempt, WorkRow, utcnow
from ling.kernel.work import children, runtime
from tests.integration.test_work import Model, advance, command, get
from tests.integration.test_work_controls import propose
from tests.unit.test_agent_workspace import Engine, crash


def local(monkeypatch, tmp_path):
    root = tmp_path / "selected"
    root.mkdir(mode=0o700)
    monkeypatch.setenv("LING_WORK_RUNNER_DIR", str(root))
    return root


async def worker(e, complete):
    stop = asyncio.Event()
    task = asyncio.create_task(runtime.run(stop, e.settings, lambda: None))
    try:
        async with asyncio.timeout(7):
            while not task.done() and not complete():
                await asyncio.sleep(0.03)
        assert complete()
    finally:
        stop.set()
        await asyncio.wait_for(task, 5)


@pytest.mark.parametrize("change", ["active", "expired", "stop", "forget", "withdraw"])
async def test_fresh_worker_only_recovers_the_local_attempt(
    logged_in, monkeypatch, tmp_path, change
):
    e = logged_in
    local(monkeypatch, tmp_path)
    engine = Engine(tmp_path, "running")
    wid = await propose(e, monkeypatch)
    _, attempt, _, _ = await children.reserve(e.settings, utcnow())
    work = await crash(tmp_path, attempt.id)
    assert work.exists()
    if change == "expired":
        await children.reserve(e.settings, attempt.expires_at)
    elif change == "stop":
        await command(e, wid, "stop_child", target=attempt.id)
    elif change in {"forget", "withdraw"}:
        await command(e, wid, change)
    monkeypatch.setattr(agent_runners, "spawn", engine.spawn)
    await worker(e, lambda: not work.parent.exists())
    assert [a[1] for a in engine.actions] == ["ps", "rm", "ps"]
    async with session_scope() as db:
        row = await db.get(WorkRow, wid)
        stored = await db.get(WorkAttempt, attempt.id)
        if change == "forget":
            assert row.state == "forgotten" and not stored.package and not stored.receipt
            return
        assert stored.state == "unknown" and stored.receipt["local_stopped"] is True
        assert row.spent == 2
    projection = await get(e, wid)
    child = next(a for a in projection["attempts"] if a["id"] == attempt.id)
    assert child["state"] == "unknown" and child["local_stopped"] is True
    assert "unfinished" not in str(projection)
    if change == "withdraw":
        assert child["superseded"] and child["receipt"] == {}
        return
    m = Model(dict(action="delegate", runner="codex", text="sample"))
    assert await advance(e.settings, m)
    item = next(a for a in m.inputs[0]["委派"] if a["id"] == attempt.id)
    assert item["本机执行已停止"] and item["state"] == "unknown"
    assert "unfinished" not in str(m.inputs)
    current = await get(e, wid)
    assert [a["id"] for a in current["attempts"] if a["runner"] == "codex"] == [attempt.id]
    assert not await children.advance(e.settings, Model())
    assert [a[1] for a in engine.actions] == ["ps", "rm", "ps"]


@pytest.mark.parametrize("host", ["clean", "offline"])
async def test_withdraw_during_execution_reports_local_stop_only_with_evidence(
    logged_in, monkeypatch, tmp_path, host
):
    e = logged_in
    scratch = local(monkeypatch, tmp_path)
    engine = Engine(tmp_path, "ignore")
    wid = await propose(e, monkeypatch, mode="hang")
    if host == "offline":
        monkeypatch.setattr(agent_runners, "spawn", engine.spawn)
    task = asyncio.create_task(children.advance(e.settings, Model()))
    try:
        async with asyncio.timeout(6):
            while True:
                child = next(a for a in (await get(e, wid))["attempts"] if a["runner"] == "codex")
                if child["receipt"].get("native") == "started":
                    break
                await asyncio.sleep(0.04)
        if host == "offline":
            engine.mode = "offline"
        await command(e, wid, "withdraw")
        assert await asyncio.wait_for(task, 12)
    finally:
        if not task.done():
            task.cancel()
            await asyncio.gather(task, return_exceptions=True)
    child = next(a for a in (await get(e, wid))["attempts"] if a["runner"] == "codex")
    assert child["superseded"] and child["receipt"] == {}
    assert child["local_stopped"] == (host == "clean")
    assert child["state"] == ("unknown" if host == "clean" else "stop_unconfirmed")
    if host == "offline":
        assert list(scratch.iterdir())
        engine.mode = "running"
        await worker(e, lambda: not list(scratch.iterdir()))
        item = next(a for a in (await get(e, wid))["attempts"] if a["runner"] == "codex")
        assert item["state"] == "unknown" and item["local_stopped"] is True
        assert item["receipt"] == {}
    assert not list(scratch.iterdir())


@pytest.mark.parametrize("action", ["original", "stop_child", "revise"])
async def test_late_exit_releases_only_its_own_wait(logged_in, monkeypatch, tmp_path, action):
    from ling.kernel.work import external

    e = logged_in
    local(monkeypatch, tmp_path)
    engine = Engine(tmp_path, "running")
    wid = await propose(e, monkeypatch)
    _, attempt, _, _ = await children.reserve(e.settings, utcnow())
    work = await crash(tmp_path, attempt.id)
    if action == "revise":
        await command(e, wid, "revise", text="第二版只写题记")
    elif action == "stop_child":
        await command(e, wid, "stop_child", target=attempt.id)
    if action != "original":
        assert await advance(
            e.settings, Model(dict(action="delegate", runner="codex", text="另一份工作"))
        )
    assert await advance(e.settings, Model(dict(action="wait", condition="children")))
    assert (await get(e, wid))["state"] == "children"
    monkeypatch.setattr(agent_runners, "spawn", engine.spawn)
    assert await external.recover(e.settings) == 1 and not work.parent.exists()
    status = await get(e, wid)
    event = (await get(e, wid, "/events"))[-1]
    assert event["kind"] == "child" and event["revision"] == attempt.revision
    if action == "original":
        assert status["state"] == "ready"
    else:
        assert status["state"] == "children"
        fresh = next(a for a in status["attempts"] if a["state"] == "approval")
        assert fresh["id"] != attempt.id
        await command(e, wid, "decline", target=fresh["id"])
        assert (await get(e, wid))["state"] == "ready"
    assert not await external.recover(e.settings)
