"""An old database must never authorize a replay, even if the device has since finished."""

import asyncio
import shutil
import subprocess
from datetime import timedelta

import pytest
from sqlalchemy import select
from sqlalchemy.engine import make_url
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

from ling.domains.desktop import computer_use as cu
from ling.domains.desktop.service import lock_device
from ling.infra.db import session_scope
from ling.infra.models import utcnow
from ling.kernel.work.restore import quarantine
from tests.integration.test_computer_use import MATERIAL
from tests.integration.test_computer_use import wire as wire
from tests.integration.test_migrations import TEST_DB_URL, _temporary_database


@pytest.mark.parametrize("point", ["queued", "prepared", "issued", "approval"])
async def test_restore_retires_permissions_and_retains_old_operations_for_lookup(wire, point):
    e = wire.env
    await wire.grant(confirm_input=point == "approval")
    item = await wire.start()
    if point in {"prepared", "issued"}:
        proposal = await wire.prepare()
        if point == "issued":
            issued = await wire.issue(proposal)
    if point == "approval":
        await wire.send(wire.observation(await wire.watch()))
        await wire.recv("unwatch")
        assert (await wire.detail(item))["decision"]["text"] == MATERIAL
    async with session_scope() as db:
        previous = await lock_device(db, e.settings.actor_id)
        pair = previous.pairing_rev
        epoch = previous.computer_epoch
        old = previous.token_hash
        await quarantine(db, {})
        await quarantine(db, {})
    await wire.close()
    async with session_scope() as db:
        restored = await db.get(cu.Device, e.settings.actor_id)
        assert restored.pairing_rev == pair and restored.token_hash == old
        assert not restored.computer_link and restored.computer_epoch > epoch
        original = await db.get(cu.Grant, "grant_a")
        assert original.revoked_at and original.revision == 2
        run = await db.get(cu.Run, item["id"])
        assert not run.decision and not run.sealed and run.reason == "backup_restored"
        if point == "issued":
            assert run.state == "stopping" and restored.computer_input["op_id"] == issued["op_id"]
            restored.computer_input = {
                **restored.computer_input,
                "until": (utcnow() - timedelta(seconds=1)).timestamp(),
            }
        else:
            assert run.state == "ended" and run.outcome == "unresolved"
        if point == "prepared":
            assert (await db.get(cu.Step, proposal["op_id"])).effect == "unknown"
    await wire.connect()
    if point == "issued":
        query = await wire.recv("status")
        assert query["op_id"] == issued["op_id"]
        await wire.send({**query, "receipt": None})
        await wire.recv("ack")
        assert (await wire.detail(item))["outcome"] == "unresolved"
    assert not (await wire.status())["grants"]
    assert (await wire.command(await wire.detail(item), "resume")).status_code == 409
    await wire.grant(key="fresh")
    fresh = await wire.start(grant_id="fresh")
    assert (await wire.watch())["run_id"] == fresh["id"]


async def test_real_postgres_snapshot_predating_a_success_cannot_release_it_twice(wire, tmp_path):
    if not all(shutil.which(tool) for tool in ("pg_dump", "pg_restore")):
        pytest.skip("需要 PostgreSQL 备份与恢复命令")
    await wire.grant()
    run = await wire.start()
    actor = wire.env.settings.actor_id
    schema = wire.env.settings.db_search_path
    assert schema.startswith("t_") and make_url(TEST_DB_URL).database == "ling_test"
    backup = tmp_path / "queued.dump"

    def dsn(uri):
        return make_url(uri).set(drivername="postgresql").render_as_string(hide_password=False)

    await asyncio.to_thread(
        subprocess.run,
        ["pg_dump", "-Fc", "-n", schema, "-f", str(backup), dsn(TEST_DB_URL)],
        check=True,
    )
    issued = await wire.issue(await wire.prepare())
    await wire.send(wire.proof(issued))
    await wire.recv("unwatch")

    async def inspect_restored(uri):
        engine = create_async_engine(uri, connect_args={"server_settings": {"search_path": schema}})
        try:
            sessions = async_sessionmaker(engine, expire_on_commit=False)
            async with sessions.begin() as db:
                assert (await db.get(cu.Run, run["id"])).state == "queued"
                await quarantine(db, {})
            async with sessions() as db:
                restored = await db.get(cu.Run, run["id"])
                assert restored.state == "ended" and restored.outcome == "unresolved"
                assert not await cu.grants(db, await db.get(cu.Device, actor))
                assert not await db.scalar(select(cu.Step))
        finally:
            await engine.dispose()

    def restore_copy():
        with _temporary_database() as uri:
            subprocess.run(
                ["pg_restore", "--exit-on-error", "-d", dsn(uri), str(backup)], check=True
            )
            asyncio.run(inspect_restored(uri))

    await asyncio.to_thread(restore_copy)
    assert (await wire.detail(run))["outcome"] == "achieved"
