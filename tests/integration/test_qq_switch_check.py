"""Inspect both previous releases without touching their windows or contacting a channel."""

from __future__ import annotations

import asyncio
import json
from contextlib import ExitStack

import pytest
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession, create_async_engine

from ling.qq_switch_check import _ref, check, inspect
from tests.integration.qq_switch_upgrade import _connection, _copy
from tests.integration.test_astrbot_memory_import import OWNER_QQ
from tests.integration.test_migrations import _fresh_db_at, _run_alembic
from tests.integration.test_platform_window_identity import _route
from tests.integration.test_private_continuity import _scope

pytestmark = pytest.mark.w0_web


@pytest.mark.parametrize("origin", ["0186_merge_voice_video", "0187_topic_scope"])
async def test_read_only_inventory_and_scope_delta(logged_in, origin):
    env = logged_in
    _, first, target = await _scope(env, grant=False)
    group, _ = await _route(env, account="100001")
    second, _ = await _route(env, account="100002", namespaces=("second", "other"))
    stack = ExitStack()
    try:
        url = await asyncio.to_thread(stack.enter_context, _fresh_db_at(origin))
        async with _connection(url) as db:
            await _copy(env, db)
            old = await check(url)
            assert old["status"] == "standalone" and old["head"] == origin
            assert old["inventory"]["memories"]["rows"] == 2
            assert set(item["status"] for item in old["accounts"].values()) == {"candidate"}
            for revision in ("0196_group_transfer", "0197_motive_proofs"):
                await asyncio.to_thread(_run_alembic, "upgrade", url, revision)
                partial = await check(url)
                assert partial["head"] == revision and partial["status"] == "standalone"
                with pytest.raises(ValueError, match="incompatible baseline"):
                    await check(url, old)
            await asyncio.to_thread(_run_alembic, "upgrade", url, "head")
            current = await check(url, old)
            assert current["status"] == "matched", current.get("changed")
            assert current["head"] == "0199_device_attention"
            assert current == await check(url, old)
            assert current["groups"][_ref(group)]["group"] == current["groups"][_ref(second)]["group"]
            assert current["groups"][_ref(group)]["state"] == "native"
            assert set(item["status"] for item in current["accounts"].values()) == {"confirmed"}
            person, = current["logins"].values()
            assert person["imports"]["after"] == 2
            assert person["targets"][_ref(first)]["after"] == 2
            assert person["targets"][_ref(first)]["verified_gists"] == 1
            limited = person["targets"][_ref(target)]
            assert limited["verified_gists"] == 0
            assert limited["removed"] == 2 and limited["added"] == limited["after"] == 0
            for sample in (OWNER_QQ, "周四晚上", "古典吉他", "100002", "街景", "onebot-default"):
                assert json.dumps(sample, ensure_ascii=False) not in json.dumps(current, ensure_ascii=False)
            engine = create_async_engine(url)
            try:
                async with AsyncSession(engine) as session:
                    assert (await inspect(session, old))["status"] == "matched"
                    assert await session.scalar(text("SHOW transaction_read_only")) == "on"
                    assert await session.scalar(text("SHOW transaction_isolation")) == "repeatable read"
            finally:
                await engine.dispose()
            baseline = json.loads(json.dumps(old))
            prior, = baseline["logins"].values()
            prior["targets"][_ref(first)]["before"] += 1
            assert (await check(url, baseline))["status"] == "baseline_changed"
            route = await db.fetchrow("SELECT id, private_route FROM actor_accounts LIMIT 1")
            await db.execute("""
                UPDATE actor_accounts SET private_route =
                  jsonb_set(private_route::jsonb,'{receiver}',to_jsonb('1200099'::text))::json WHERE id=$1
            """, route["id"])
            wrong = await check(url, old)
            assert wrong["status"] == "invalid_mapping"
            assert wrong["accounts"][_ref(route["id"])]["status"] == "mismatch"
            await db.execute("UPDATE actor_accounts SET private_route=$1 WHERE id=$2", route["private_route"], route["id"])
            await db.execute("UPDATE group_sources SET receiver='1200099' WHERE window_id=$1", group)
            wrong = await check(url, old)
            assert wrong["status"] == "invalid_mapping"
            assert wrong["groups"][_ref(group)]["state"] == "mismatch"
            await db.execute("UPDATE group_sources SET receiver='100001' WHERE window_id=$1", group)
            assert (await check(url, old))["status"] == "matched"
            sample = await db.fetchrow("SELECT id, import_proof, import_batch FROM memories LIMIT 1")
            await db.execute("UPDATE memories SET import_proof=NULL, import_batch='invalid' WHERE id=$1", sample["id"])
            wrong = await check(url, old)
            assert wrong["status"] == "invalid_mapping"
            assert wrong["backfill_issues"] == {"ledgers": 0, "proofs": 1, "batches": 1}
            await db.execute("UPDATE memories SET import_proof=$2, import_batch=$3 WHERE id=$1",
                             sample["id"], sample["import_proof"], sample["import_batch"])
            await db.execute("UPDATE private_continuity SET revision=1")
            wrong = await check(url, old)
            assert wrong["status"] == "invalid_mapping" and wrong["backfill_issues"]["ledgers"] > 0
            await db.execute("UPDATE private_continuity SET revision=0")
            await db.execute("UPDATE memories SET text='另一个副本' WHERE id = (SELECT min(id) FROM memories)")
            drifted = await check(url, old)
            assert drifted["status"] == "different_snapshot" and drifted["changed"] == ["memories"]
            assert "logins" not in drifted
    finally:
        await asyncio.to_thread(stack.close)
