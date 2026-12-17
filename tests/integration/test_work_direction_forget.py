"""Forget only a chosen direction, including across a restore with a newer source."""

import asyncio
import json
import os
import shutil
import subprocess
import sys
from datetime import timedelta

import pytest
from deploy.backup import restore_full
from sqlalchemy import select
from sqlalchemy.engine import make_url

from ling.domains.goals.service import GoalsService
from ling.infra.db import session_scope
from ling.infra.models import GoalRow, IdempotencyKey, User, utcnow
from ling.kernel.independent_activity import consider
from tests.integration.test_migrations import _fetch, _run_alembic, _temporary_database
from tests.integration.test_solitude import _start
from tests.integration.test_work import Model, advance, command, get, post
from tests.integration.test_work_conditions import tick
from tests.integration.test_work_direction import HEADERS, NEW, NOTE, TITLE, add, change, goals


async def forget(e, item, code=200, *, origin=HEADERS, fields=None):
    response = await e.client.post(
        "/v1/goals/" + item["goal_id"] + "/forget",
        headers=origin,
        json={"expected": item["revision"], **(fields or {})},
    )
    assert response.status_code == code, response.text
    assert NOTE not in response.text and TITLE not in response.text


@pytest.mark.parametrize(
    "actor", ["member", "other_role", "cross_origin", "stale", "extra", "owner"]
)
async def test_only_a_current_deliberate_owner_choice_can_forget_a_direction(logged_in, actor):
    e = logged_in
    first = await add(e)
    other = await add(e, key="separate", title="我的另一件事")
    async with session_scope() as db:
        foreign = await GoalsService(db, actor_id="other").create_goal(title="另一位角色")
        if actor == "member":
            owner = await db.scalar(select(User).where(User.subject_id == e.subject_id))
            owner.role = "member"
    if actor == "owner":
        await forget(e, first)
        await forget(e, first, 404)
        await add(e, code=409)
        await change(e, first, 404, note="旧页面不能重建")
        assert await goals(e) == [other]
        assert TITLE not in (await e.client.get("/v1/dashboard")).text
    elif actor == "other_role":
        await forget(e, dict(goal_id=foreign.goal_id, revision=foreign.revision), 404)
    elif actor == "member":
        await forget(e, first, 403)
    elif actor == "stale":
        await change(e, first, state="dropped")
        await forget(e, first, 409)
    elif actor == "extra":
        await forget(e, first, 422, fields={"forget_all": True})
    elif actor == "cross_origin":
        await forget(e, first, 403, origin={"Origin": "https://example.invalid"})
    async with session_scope() as db:
        previous = await db.get(GoalRow, first["goal_id"])
        assert (previous is None) == (actor == "owner")
        if previous:
            assert previous.note == NOTE
        assert (await db.get_one(GoalRow, foreign.goal_id)).title == "另一位角色"
        assert (await db.get_one(GoalRow, other["goal_id"])).title == other["title"]
        ids = (
            await db.execute(
                select(IdempotencyKey.key, IdempotencyKey.result_ref).where(
                    IdempotencyKey.scope.like("goal.%")
                )
            )
        ).all()
        assert TITLE not in str(ids) and NOTE not in str(ids)


@pytest.mark.parametrize("when", ["wait", "deciding", "later"])
async def test_losing_a_direction_revokes_its_input_without_losing_the_commission(logged_in, when):
    e = logged_in
    item = await add(e)
    win = (await e.client.post("/v1/sessions", json={"title": "本人私聊"})).json()["session_id"]
    wid = (
        await post(
            e,
            dict(
                objective="交一首短诗", goal_id=item["goal_id"], delivery="deliver", window_id=win
            ),
        )
    )["id"]
    initial = await tick(e, utcnow(), dict(action="write", text="水面一条蓝丝带"))
    assert NOTE in str(initial["方向"])
    draft = (await get(e, wid))["latest"]
    if when == "deciding":

        async def delayed():
            await forget(e, item)
            return dict(action="write", text=NOTE)

        model = Model(delayed)
        assert await advance(e.settings, model)
        assert NOTE in str(model.inputs[0])
        assert (await get(e, wid))["latest"] == draft
    else:
        if when == "wait":
            await tick(e, utcnow(), dict(action="wait", condition="goal_changed"))
        await forget(e, item)
    view = await tick(e, utcnow() + timedelta(minutes=2), dict(action="stop", note="想改约"))
    assert not view["方向"] and NOTE not in str(view) and TITLE not in str(view)
    if when == "wait":
        assert view["上一步观察"] == {"goal_changed": True}
    after = await get(e, wid)
    assert after["state"] == "negotiation" and after["delivery"]["mode"] == "deliver"
    assert not after["direction"]
    assert "水面一条蓝丝带" in str(await get(e, wid, "/artifacts/" + str(draft)))
    await post(e, dict(objective="其他事", goal_id=item["goal_id"]), key="another", code=409)


async def test_forgetting_work_cannot_remove_an_independent_direction(logged_in):
    e = logged_in
    item = await add(e)
    wid = (await post(e, dict(objective="已登记但放下", goal_id=item["goal_id"])))["id"]
    await command(e, wid, "forget")
    assert await goals(e) == [item]
    slot = utcnow()
    stale = await _start(e, slot)

    async def delayed():
        await forget(e, item)
        return dict(action="direction", title=TITLE, note=NOTE)

    old = Model(delayed)
    await consider(e.settings, old, now=slot, **stale)
    assert NOTE in str(old.inputs[0]["长期方向"])
    later = slot + timedelta(days=1)
    model = Model(dict(action="rest"))
    await consider(e.settings, model, now=later, **await _start(e, later))
    assert model.inputs and NOTE not in str(model.inputs) and TITLE not in str(model.inputs)
    assert not await goals(e)


def test_offline_direction_decisions_match_real_old_postgres_rows(tmp_path, monkeypatch):
    from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

    if not all(shutil.which(tool) for tool in ("pg_dump", "pg_restore", "psql")):
        pytest.skip("此项需要 PostgreSQL 备份和恢复命令")
    names = ["forgotten", "corrected", "untouched", "already_updated", "older"]

    def dsn(url):
        return make_url(url).set(drivername="postgresql").render_as_string(hide_password=False)

    async def write(url, before=None):
        engine = create_async_engine(url)
        try:
            async with async_sessionmaker(engine, expire_on_commit=False).begin() as db:
                service = GoalsService(db, actor_id="role")
                if before is None:
                    rows = {
                        name: await service.create_goal(
                            title=TITLE + name, note=NOTE, request_key=name
                        )
                        for name in names
                    }
                    rows["already_updated"] = await service.update_goal(
                        rows["already_updated"].goal_id, note=NEW
                    )
                    return rows
                await service.forget_goal(
                    before["forgotten"].goal_id, expected=before["forgotten"].revision
                )
                await service.update_goal(before["corrected"].goal_id, note=NEW)
                await service.update_goal(before["older"].goal_id, state="dropped")
                later = await service.create_goal(title="后来才有", request_key="delayed")
                await service.forget_goal(later.goal_id, expected=later.revision)
        finally:
            await engine.dispose()

    with _temporary_database() as url, _temporary_database() as target:
        # These tables and the privacy decision must work even without work queues.
        _run_alembic("upgrade", url, "0145_persona_appearance")
        before = asyncio.run(write(url))
        dump = tmp_path / "goals.dump"
        subprocess.run(["pg_dump", "-Fc", "-f", str(dump), dsn(url)], check=True)
        asyncio.run(write(url, before))
        subprocess.run(["pg_restore", "--exit-on-error", "-d", dsn(target), str(dump)], check=True)

        def query(u, sql):
            return subprocess.check_output(
                ["psql", dsn(u), "-At", "-v", "ON_ERROR_STOP=1", "-c", sql], text=True
            )

        class Original:
            def run(self, *args):
                return query(url, args[-1])

        def local(*args, source=None, **kwargs):
            if args[0] == "exec":
                return query(target, args[-1])
            assert args[-2:] == ("-m", "ling.domains.goals.restore")
            assert "current-image" in args
            payload = source.read_text()
            assert json.loads(payload)
            assert all(
                value not in payload
                for value in (TITLE, NOTE, NEW, "delayed", "后来才有", "corrected")
            )
            subprocess.run(
                [sys.executable, *args[-2:]],
                input=source.read_bytes(),
                check=True,
                env={
                    "PATH": os.defpath,
                    "PYTHONPATH": os.pathsep.join(sys.path),
                    "LING_ENV": "test",
                    "LING_TEST_MODE": "1",
                    "LING_DATABASE_URL": target,
                },
            )

        monkeypatch.setattr(restore_full, "docker", local)
        sql = "SELECT title,note FROM goals ORDER BY title"
        assert len(asyncio.run(_fetch(target, sql))) == 5
        for _ in range(2):
            restore_full.quarantine_work(
                "db",
                tmp_path,
                "backup-image",
                {"POSTGRES_PASSWORD": "fixture"},
                Original(),
                replay_image="current-image",
            )
            assert asyncio.run(_fetch(target, sql)) == [
                (TITLE + "already_updated", NEW),
                (TITLE + "untouched", NOTE),
            ]
        stored = (
            "SELECT scope,key FROM idempotency_keys WHERE scope LIKE 'goal.%' ORDER BY scope,key"
        )
        assert asyncio.run(_fetch(target, stored)) == asyncio.run(_fetch(url, stored))

        async def replay():
            from ling.domains.goals.service import GoalConflict

            engine = create_async_engine(target)
            try:
                async with async_sessionmaker(engine).begin() as db:
                    service = GoalsService(db, actor_id="role")
                    valid = await service.create_goal(
                        title=TITLE + "untouched", note=NOTE, request_key="untouched"
                    )
                    assert valid.goal_id == before["untouched"].goal_id
                    for name in ["forgotten", "corrected", "delayed"]:
                        with pytest.raises(GoalConflict):
                            await service.create_goal(
                                title="后来才有" if name == "delayed" else TITLE + name,
                                note=None if name == "delayed" else NOTE,
                                request_key=name,
                            )
            finally:
                await engine.dispose()

        asyncio.run(replay())
