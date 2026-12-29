"""Rehearse the reviewed PostgreSQL transition with a copy of the synthetic HTTP fixture."""

from __future__ import annotations

import asyncio
import io
import json
from contextlib import ExitStack, asynccontextmanager
from time import perf_counter

import asyncpg
import pytest
from deploy.update import git_schema
from sqlalchemy.engine import make_url

from ling.qq_switch_check import check
from tests.integration.test_git_graph import FOLDER, PROFILE, _steps
from tests.integration.test_migrations import _fresh_db_at, _run_alembic

_TABLES = (
    "subjects", "users", "actor_accounts", "connector_instances", "windows", "messages",
    "operations", "delivery_receipts", "consent_rules", "session_policies", "memories",
    "memory_gist_batches", "memory_gists", "entities", "memory_entities", "outbox_events",
)
_BEFORE = "0186_merge_voice_video"


@asynccontextmanager
async def _connection(url):
    target = make_url(str(url))
    assert target.host in {"127.0.0.1", "::1", "localhost"}
    assert target.database == "ling_test" or target.database.startswith("ling_mig_")
    db = await asyncpg.connect(target.set(drivername="postgresql").render_as_string(hide_password=False))
    try:
        yield db
    finally:
        await db.close()


async def _copy(env, old):
    async with _connection(env.settings.database_url) as src, old.transaction():
        for table in _TABLES:
            columns = await old.fetch(
                "SELECT column_name FROM information_schema.columns "
                "WHERE table_schema = 'public' AND table_name = $1 ORDER BY ordinal_position", table,
            )
            names = [r[0] for r in columns]
            assert names
            stream = io.BytesIO()
            await src.copy_from_table(table, schema_name=env.schema, columns=names, output=stream)
            stream.seek(0)
            if table == "connector_instances":
                await old.execute("CREATE TEMP TABLE staged (LIKE connector_instances) ON COMMIT DROP")
                await old.copy_to_table("staged", columns=names, source=stream)
                await old.execute("INSERT INTO connector_instances SELECT * FROM staged ON CONFLICT DO NOTHING")
            else:
                await old.copy_to_table(table, columns=names, source=stream)
        # Old uploads had neither a batch id nor the indication of a new-format batch.
        await old.execute("""
            UPDATE memories SET import_source = (import_source::jsonb - 'batch_version')::json
            WHERE import_key IS NOT NULL
        """)


async def _protected(db):
    result = {}
    for table in ("windows", "memories", "memory_gist_batches", "memory_gists", "messages",
                  "operations", "delivery_receipts", "outbox_events"):
        result[table] = tuple(await db.fetchrow(f"""
            SELECT count(*), sum(hashtextextended(
                (to_jsonb(r) - 'import_proof' - 'import_batch' - 'platform_received_at')::text, 0
            )) FROM {table} r
        """))
    return result


async def _upgrade(db, url, *, cancel):
    facts = json.loads(await db.fetchval(git_schema.FACTS))
    assert facts["heads"] == [_BEFORE]
    # The last pre-switch writer still holds a row. Cancel only our own migration,
    # then retry from the untouched base once the same writer has finished.
    async with db.transaction():
        await db.fetchval("SELECT id FROM memories ORDER BY id LIMIT 1 FOR UPDATE")
        start = perf_counter()
        migration = asyncio.create_task(git_schema.migrate_chain(
            url, facts["cluster"], facts["database"], FOLDER, _steps(_BEFORE), facts["shape"], None, PROFILE,
        ))
        try:
            async with asyncio.timeout(10):
                while not migration.done():
                    wait = await db.fetchval("""
                        SELECT EXTRACT(epoch FROM clock_timestamp() - waitstart)
                        FROM pg_locks WHERE relation='memories'::regclass AND NOT granted
                        AND database=(SELECT oid FROM pg_database WHERE datname=current_database())
                        AND pg_backend_pid()=ANY(pg_blocking_pids(pid))
                    """)
                    if wait is not None:
                        break
                    await asyncio.sleep(0.01)
                else:
                    await migration
                    pytest.fail("migration did not wait for the writer")
        except BaseException:
            migration.cancel()
            await asyncio.gather(migration, return_exceptions=True)
            raise
        if cancel:
            migration.cancel()
            with pytest.raises(asyncio.CancelledError):
                await migration
    if cancel:
        assert json.loads(await db.fetchval(git_schema.FACTS))["heads"] == [_BEFORE]
        assert await db.fetchval("SELECT to_regclass('private_continuity')") is None
    else:
        assert await migration in (PROFILE["shape"], PROFILE["shape_with_btree_gist"])
        print(f"QQ-SCALE {_BEFORE} to {PROFILE['head']} {perf_counter() - start:.3f}s lock={wait:.6f}s", flush=True)


async def rehearse(env, count):
    stack = ExitStack()
    try:
        url = await asyncio.to_thread(stack.enter_context, _fresh_db_at(_BEFORE))
        async with _connection(url) as old:
            await _copy(env, old)
            before = await _protected(old)
            assert before["memories"][0] == count and before["memory_gists"][0] == 329
            assert before["delivery_receipts"][0] >= 1
            start = perf_counter()
            baseline = await check(url)
            assert baseline["status"] == "standalone"
            print(f"QQ-SCALE old audit {perf_counter() - start:.3f}s", flush=True)
            await _upgrade(old, url, cancel=True)
            await _upgrade(old, url, cancel=False)
            after = await _protected(old)
            assert after == before, [table for table in before if before[table] != after[table]]
            assert not await old.fetchval("SELECT count(*) FROM messages WHERE platform_received_at IS NOT NULL")
            assert await old.fetchval("""
                SELECT count(*) FROM memories WHERE import_batch IS NOT NULL
                AND import_proof IS NOT NULL AND import_proof <> 'unverified'
            """) == 184
            assert tuple(await old.fetchrow("SELECT count(*), count(DISTINCT group_id) FROM group_sources")) == (3, 2)

            start = perf_counter()
            result = await check(url, baseline)
            print(f"QQ-SCALE new audit {perf_counter() - start:.3f}s", flush=True)
            assert result["status"] == "matched", (result["status"], result["changed"])
            assert result["inventory"]["memories"]["rows"] == count
            assert result["inventory"]["memory_gists"]["rows"] == 329
            assert sum(data["imports"]["after"] for data in result["logins"].values()) == count - 1
            assert sum(data["imports"]["statements"] for data in result["logins"].values()) == 1
            assert max(
                target["verified_gists"] for data in result["logins"].values() for target in data["targets"].values()
            ) == 329

            async def versions():
                return [tuple(await old.fetchrow(f"""
                    SELECT count(*), sum(xmin::text::bigint) FROM {table}
                """)) for table in (*_TABLES, "group_sources", "group_identities", "private_continuity")]

            upgraded = await versions()
            await asyncio.to_thread(_run_alembic, "upgrade", url, "head")
            assert await versions() == upgraded
    finally:
        await asyncio.to_thread(stack.close)
