"""Independent service lifetimes using one isolated PostgreSQL schema and a scripted model."""

import asyncio
import json
import os
import sys
from datetime import timedelta

import pytest

from ling.infra.models import utcnow
from tests.integration.test_work import Model, advance, command, get, post


def _settings(cfg):
    from ling.config import Settings

    assert cfg["database_url"].endswith("127.0.0.1:55432/ling_test") and cfg[
        "db_search_path"
    ].startswith("t_")
    from pathlib import Path

    cfg["data_dir"] = Path(cfg["data_dir"])
    return Settings(
        **cfg,
        env="test",
        test_mode=True,
        access_mode="off",
        onebot_ws_port=None,
        qqbot_enabled=False,
        cookie_secure=False,
        bili_watch_enabled=False,
        attention_tickets_enabled=False,
    )


async def _lifetime(cfg, previous, waiting):
    from httpx import ASGITransport, AsyncClient

    from ling.app import create_app
    from ling.kernel.work import runtime
    from tests.integration.conftest import WEB_ORIGIN, TestEnv

    settings = _settings(cfg)
    app = create_app(settings)
    async with (
        app.router.lifespan_context(app),
        AsyncClient(
            transport=ASGITransport(app=app), base_url=WEB_ORIGIN, headers={"Origin": WEB_ORIGIN}
        ) as client,
    ):
        assert (
            await client.post(
                "/v1/auth/login",
                json={
                    "username": cfg["bootstrap_admin_user"],
                    "password": cfg["bootstrap_admin_password"],
                },
            )
        ).is_success
        env = TestEnv(client=client, settings=settings, schema=cfg["db_search_path"], app=app)
        if previous is None:
            wid = (await post(env, dict(objective="写一段换乘的故事")))["id"]
            model = Model(
                dict(action="write", text="从第一站出发"), dict(action="ask", text="下一站去哪里")
            )
            terminal = waiting
            if waiting == "knowledge_changed":
                model = Model(
                    dict(action="write", text="从第一站出发"),
                    dict(action="search", text="destination"),
                    dict(action="wait", condition="knowledge_changed"),
                )
        else:
            wid, ref = previous
            assert (await get(env, wid, f"/artifacts/{ref}"))["body"] == "从第一站出发"
            model = Model(dict(action="submit", ref=ref, note="核对开头和目的地"))
            terminal = "completed"
            if waiting == "knowledge_changed":
                model = Model(
                    dict(action="search", text="destination"),
                    dict(action="submit", ref=ref, note="核对开头和目的地"),
                )
        stop = asyncio.Event()
        task = asyncio.create_task(runtime.run(stop, settings, lambda: model))
        try:
            async with asyncio.timeout(10):
                while (item := await get(env, wid))["state"] != terminal:
                    await asyncio.sleep(0.03)
        finally:
            stop.set()
            await task
        if previous is None:
            assert item["latest"]
            if waiting == "input":
                assert item["question_id"]
            else:
                assert item["waiting"]["query"] == "destination"
            return [wid, item["latest"]]
        assert len(model.inputs) == (1 if waiting == "input" else 2)
        assert model.inputs[0]["已读回的最新稿"]["body"] == "从第一站出发"
        if waiting == "input":
            assert model.inputs[0]["补充"] == "去海边"
        else:
            assert model.inputs[0]["上一步观察"] == {
                "knowledge_changed": True,
                "query": "destination",
            }
            assert "去海边" in str(model.inputs[1]["上一步观察"])
        assert model.inputs[0]["可用助手"] == []
        return [wid, item["latest"]]


def _config(env):
    return {
        k: str(getattr(env.settings, k))
        for k in (
            "actor_id",
            "persona_id",
            "root_key",
            "data_dir",
            "database_url",
            "db_search_path",
            "bootstrap_admin_user",
            "bootstrap_admin_password",
        )
    }


def _environment(cfg):
    return {
        "PATH": os.defpath,
        "PYTHONPATH": os.pathsep.join(sys.path),
        "LING_ENV": "test",
        "LING_DATABASE_URL": cfg["database_url"],
        "LING_TEST_DATABASE_URL": cfg["database_url"],
        "LING_TEST_MODE": "1",
    }


@pytest.mark.parametrize("waiting", ["input", "knowledge_changed"])
async def test_new_api_and_work_loop_after_shutdown(logged_in, waiting):
    env = logged_in
    cfg = _config(env)

    async def run(previous=None):
        script = """import asyncio,json,sys
from tests.integration.test_work_restart import _lifetime
print(json.dumps(asyncio.run(_lifetime(*json.load(sys.stdin)))))"""
        p = await asyncio.create_subprocess_exec(
            sys.executable,
            "-c",
            script,
            stdin=asyncio.subprocess.PIPE,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
            env=_environment(cfg),
        )
        try:
            out, err = await asyncio.wait_for(
                p.communicate(json.dumps([cfg, previous, waiting]).encode()), 25
            )
        finally:
            if p.returncode is None:
                p.kill()
                await p.wait()
        assert p.returncode == 0, err.decode()[-1400:]
        return json.loads(out.splitlines()[-1])

    first = await run()
    wid = first[0]
    item = await get(env, wid)
    if waiting == "input":
        await command(env, wid, "pause")
        resume = await command(env, wid, "resume")
        assert resume["state"] == "input" and resume["question_id"] == item["question_id"]
        await command(env, wid, "answer", text="去海边", target=item["question_id"])
    else:
        from ling.infra.db import session_scope
        from ling.infra.models import WorkRow
        from tests.integration.test_work_preservation import fact

        await fact("destination", "去海边")
        async with session_scope() as db:
            (await db.get(WorkRow, wid)).wake_at = utcnow() - timedelta(minutes=1)
    assert await run(first) == first
    assert (await get(env, wid))["state"] == "completed"


async def test_repeated_week_two_workers_and_missed_delivery(logged_in):
    e = logged_in
    start = utcnow()
    win = (await e.client.post("/v1/sessions", json={"title": "周记"})).json()["session_id"]
    wid = (
        await post(
            e,
            dict(
                objective="日记",
                due=start.isoformat(),
                window_id=win,
                interval_days=1,
                delivery="deliver",
                missed="skip",
            ),
        )
    )["id"]
    from ling.kernel.work import delivery

    tomorrow = start + timedelta(days=2)
    assert not await advance(e.settings, Model(), clock=lambda: tomorrow)
    skipped = await get(e, wid)
    assert (
        skipped["state"] == "ready"
        and skipped["delivery"]["state"] == "pending"
        and skipped["spent"] == 0
    )
    for day in range(7):
        now = tomorrow + timedelta(days=day + 1, minutes=1)

        def clock(at=now):
            return at

        started = asyncio.Event()
        go = asyncio.Event()

        async def write(index=day, signal=started, wait=go):
            signal.set()
            await wait.wait()
            return dict(action="write", text=f"第{index}篇")

        task = asyncio.create_task(advance(e.settings, Model(write), clock=clock))
        await asyncio.wait_for(started.wait(), 4)
        try:
            assert not await advance(e.settings, Model(), clock=clock)
        finally:
            go.set()
            assert await task
        ref = (await get(e, wid))["latest"]
        assert await advance(
            e.settings, Model(dict(action="submit", ref=ref, note="核对日期")), clock=clock
        )
        assert (await get(e, wid))["state"] == "delivering"
        assert await delivery.dispatch(e.settings, clock=clock)
        item = await get(e, wid)
        assert item["state"] == "ready" and item["last_cycle"] == ref
        assert (await get(e, wid, f"/artifacts/{ref}"))["body"] == f"第{day}篇"
        assert not await delivery.dispatch(e.settings, clock=clock)
    assert item["spent"] == 14


async def _race():
    from sqlalchemy import text

    from ling.infra.db import dispose_engine, init_engine, session_scope

    settings = _settings(json.loads(sys.stdin.readline()))
    init_engine(settings)
    try:
        async with session_scope() as db:
            assert await db.scalar(text("select current_schema()")) == settings.db_search_path
        print("ready", flush=True)
        assert sys.stdin.readline().strip() == "go"
        model = Model({"action": "ask", "text": "看到花期，想选哪天？"})
        ran = await advance(settings, model)
        if ran:
            assert model.inputs[0]["上一步观察"] == {"knowledge_changed": True, "query": "lilac"}
    finally:
        await dispose_engine()
    # The parent consumes the last line. Pool shutdown can write diagnostics to stdout.
    print(json.dumps([ran, len(model.inputs)]), flush=True)


async def test_competing_worker_processes_observe_one_change(logged_in):
    from ling.infra.db import session_scope
    from ling.infra.models import WorkRow
    from tests.integration.test_work_conditions import waiting
    from tests.integration.test_work_preservation import fact

    env = logged_in
    wid, initial = await waiting(env)
    await fact("lilac", "傍晚花开")
    async with session_scope() as db:
        (await db.get(WorkRow, wid)).wake_at = utcnow() - timedelta(seconds=1)
    cfg = _config(env)
    script = "import asyncio; from tests.integration.test_work_restart import _race; asyncio.run(_race())"
    processes = []
    try:
        async with asyncio.timeout(35):
            for _ in range(2):
                proc = await asyncio.create_subprocess_exec(
                    sys.executable,
                    "-c",
                    script,
                    stdin=asyncio.subprocess.PIPE,
                    stdout=asyncio.subprocess.PIPE,
                    stderr=asyncio.subprocess.PIPE,
                    env=_environment(cfg),
                )
                processes.append(proc)
                proc.stdin.write(json.dumps(cfg).encode() + b"\n")
            for proc in processes:
                while (line := await proc.stdout.readline()).strip() != b"ready":
                    if not line:
                        pytest.fail((await proc.stderr.read()).decode()[-1200:])
            outputs = await asyncio.gather(*(proc.communicate(b"go\n") for proc in processes))
        assert all(p.returncode == 0 for p in processes), [
            stderr.decode()[-1200:] for _, stderr in outputs
        ]
        assert sorted(json.loads(out.splitlines()[-1]) for out, _ in outputs) == [
            [False, 0],
            [True, 1],
        ]
    finally:
        for proc in processes:
            if proc.returncode is None:
                proc.kill()
                await proc.wait()
    state = await get(env, wid)
    assert state["state"] == "input" and state["spent"] == initial["spent"] + 1
    assert state["question"] == "看到花期，想选哪天？"
    events = await get(env, wid, "/events")
    assert [ev["kind"] for ev in events if ev["seq"] > initial["version"]] == [
        "knowledge_updated",
        "ask",
    ]
