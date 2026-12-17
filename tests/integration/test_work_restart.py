"""Independent service lifetimes using one isolated PostgreSQL schema and a scripted model."""

import asyncio
import json
import os
import sys
from datetime import timedelta

from ling.infra.models import utcnow
from tests.integration.test_work import Model, advance, command, get, post


async def _lifetime(cfg, previous):
    from httpx import ASGITransport, AsyncClient

    from ling.app import create_app
    from ling.config import Settings
    from ling.kernel.work import runtime
    from tests.integration.conftest import WEB_ORIGIN, TestEnv

    assert cfg["database_url"].endswith("127.0.0.1:55432/ling_test") and cfg[
        "db_search_path"
    ].startswith("t_")
    from pathlib import Path

    cfg["data_dir"] = Path(cfg["data_dir"])
    settings = Settings(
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
            terminal = "input"
        else:
            wid, ref = previous
            assert (await get(env, wid, f"/artifacts/{ref}"))["body"] == "从第一站出发"
            model = Model(dict(action="submit", ref=ref, note="核对开头和目的地"))
            terminal = "completed"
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
            assert item["question_id"] and item["latest"]
            return [wid, item["latest"]]
        assert len(model.inputs) == 1
        assert model.inputs[0]["已读回的最新稿"]["body"] == "从第一站出发"
        assert model.inputs[0]["补充"] == "去海边"
        assert model.inputs[0]["可用助手"] == []
        return [wid, item["latest"]]


async def test_new_api_and_work_loop_after_shutdown(logged_in):
    env = logged_in
    cfg = {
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
            env={
                "PATH": os.defpath,
                "PYTHONPATH": os.pathsep.join(sys.path),
                "LING_ENV": "test",
                "LING_DATABASE_URL": cfg["database_url"],
                "LING_TEST_DATABASE_URL": cfg["database_url"],
                "LING_TEST_MODE": "1",
            },
        )
        try:
            out, err = await asyncio.wait_for(
                p.communicate(json.dumps([cfg, previous]).encode()), 25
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
    await command(env, wid, "pause")
    resume = await command(env, wid, "resume")
    assert resume["state"] == "input" and resume["question_id"] == item["question_id"]
    await command(env, wid, "answer", text="去海边", target=item["question_id"])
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
