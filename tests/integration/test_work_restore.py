"""Exercise PostgreSQL recovery and the prior-version downgrade guard with synthetic work."""

import asyncio
import json
import os
import shutil
import subprocess
import sys

import pytest
from deploy.backup import restore_full
from sqlalchemy.engine import make_url

from ling.domains.work.restore import quarantine
from ling.infra.db import session_scope
from ling.infra.models import WorkRow
from ling.kernel.work import children, delivery
from tests.integration.test_migrations import (
    _current_version,
    _execute,
    _fetch,
    _run_alembic,
    _temporary_database,
)
from tests.integration.test_work import Model, advance, get, post
from tests.integration.test_work_controls import propose


async def test_restored_approval_and_ready_work_are_not_claimable(logged_in, monkeypatch):
    e = logged_in
    wid = await propose(e, monkeypatch)
    async with session_scope() as db:
        await quarantine(db, {})
    item = await get(e, wid)
    assert item["state"] == "paused" and item["external_blocked"]
    assert next(a for a in item["attempts"] if a["runner"] == "codex")["state"] == "cancelled"
    assert not await children.advance(e.settings, Model())
    assert not await advance(e.settings, Model())
    opts = (await e.client.get("/v1/agent-runners")).json()["options"]
    assert not opts["internal"] and not opts["runners"]


async def test_restored_queue_waits_for_receipt_even_if_backup_says_prepared(logged_in):
    e = logged_in
    win = (await e.client.post("/v1/sessions", json={"title": "交付"})).json()["session_id"]
    wid = (await post(e, dict(objective="旧稿", window_id=win, delivery="deliver")))["id"]
    assert await advance(e.settings, Model(dict(action="write", text="原稿")))
    ref = (await get(e, wid))["latest"]
    assert await advance(e.settings, Model(dict(action="submit", ref=ref, note="核对")))
    assert (await get(e, wid))["delivery"]["state"] == "queued"
    async with session_scope() as db:
        await quarantine(db, {})
    assert not await delivery.dispatch(e.settings)
    item = await get(e, wid)
    assert item["state"] == "receipt" and item["delivery"]["state"] == "unknown"
    async with session_scope() as db:
        await quarantine(
            db, {wid: {"actor": e.settings.actor_id, "state": "forgotten", "revision": 1}}
        )
        assert (await db.get(WorkRow, wid)).state == "forgotten"
    await get(e, wid, f"/artifacts/{ref}", 404)


def test_downgrade_preserves_work_and_offline_restore_replays_markers(monkeypatch, tmp_path):
    with _temporary_database() as url:
        _run_alembic("upgrade", url, "0146_work")
        asyncio.run(
            _execute(
                url,
                """
        INSERT INTO works(id, actor_id, request_key, fingerprint, source, objective,
        requirements, revision, epoch, cursor, state, budget, spent, delivery, progress, created_at,updated_at)
        SELECT name, 'demo', name, 'fp', '{}', 'fixture', '', 1,1,0,'ready',6,2,
               '{"mode":"none","state":"none"}','{}',now(),now()
        FROM unnest(ARRAY['forget','keep','cancel']) AS name
        """,
            )
        )
        with pytest.raises(RuntimeError, match="仍有持续事项"):
            _run_alembic("downgrade", url, "0145_persona_appearance")
        assert _current_version(url) == "0146_work"
        assert asyncio.run(_fetch(url, "SELECT count(*) FROM works")) == [(3,)]
        if not all(shutil.which(tool) for tool in ("pg_dump", "pg_restore", "psql")):
            pytest.skip("此项需要 PostgreSQL 备份和恢复命令")
        dump = tmp_path / "fixture.dump"

        def dsn(u):
            return make_url(u).set(drivername="postgresql").render_as_string(hide_password=False)

        subprocess.run(["pg_dump", "-Fc", "-f", str(dump), dsn(url)], check=True)
        asyncio.run(_execute(url, "UPDATE works SET state='forgotten' WHERE id='forget'"))
        asyncio.run(_execute(url, "UPDATE works SET state='cancelled' WHERE id='cancel'"))
        with _temporary_database() as target:
            subprocess.run(
                ["pg_restore", "--exit-on-error", "-d", dsn(target), str(dump)], check=True
            )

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
                entry = args[args.index("fixture") + 1:]
                assert entry == restore_full.restore_entrypoint(
                    "ling.kernel.work.restore", "ling.domains.work.restore"
                )
                assert (
                    "fixture" not in source.read_text() and len(json.loads(source.read_text())) == 3
                )
                subprocess.run(
                    [sys.executable, *entry],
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
            restore_full.quarantine_work(
                "db", tmp_path, "fixture", {"POSTGRES_PASSWORD": "fixture"}, Original()
            )
            rows = asyncio.run(
                _fetch(target, "SELECT id,state,objective,spent FROM works ORDER BY id")
            )
            assert rows == [
                ("cancel", "cancelled", "fixture", 2),
                ("forget", "forgotten", "", 2),
                ("keep", "paused", "fixture", 2),
            ]
        asyncio.run(_execute(url, "UPDATE works SET state='forgotten'"))
        _run_alembic("downgrade", url, "0145_persona_appearance")
        _run_alembic("upgrade", url, "0146_work")
        assert asyncio.run(_fetch(url, "SELECT count(*) FROM works")) == [(0,)]
