"""Retry only the current owner's interrupted work. Do not bypass a pause or a newer decision."""

from __future__ import annotations

import asyncio

import pytest
from sqlalchemy import select

from ling import worker
from ling.domains.memory.gist_store import TOPIC
from ling.infra.db import session_scope
from ling.infra.models import MemoryGistBatch, MemoryGistSweep, OutboxEvent, Window
from tests.integration.conftest import TestEnv
from tests.integration.test_memory_gist_library import BASE
from tests.integration.test_memory_gist_periods import _two_batches
from tests.integration.test_memory_gists import Router, latest, start
from tests.integration.test_memory_policy import _publish

pytestmark = pytest.mark.w0_web


async def retry(env: TestEnv) -> int:
    response = await env.client.post(BASE + "/refresh", json={"action": "retry"})
    assert response.status_code == 200, response.text
    return response.json()["queued"]


async def status(env: TestEnv) -> int:
    data = (await env.client.get(BASE)).json()
    graph = (await env.client.get("/v1/memory/graph?part=events")).json()
    assert graph["retryable"] == data["retryable"]
    assert "interrupted_code" not in graph.__str__() and "interrupted_code" not in data.__str__()
    return data["retryable"]


async def fail(key: str, value: str) -> str:
    async with session_scope() as db:
        task = (await db.scalars(select(OutboxEvent).where(
            OutboxEvent.topic == TOPIC, OutboxEvent.payload[key].as_string() == value,
            OutboxEvent.state == "pending",
        ))).one()
        task.state, task.attempts, task.last_error = "dead", worker.MAX_ATTEMPTS, "interrupted_code"
        return task.id


async def test_only_stalled_latest_period_can_be_restarted(
    logged_in: TestEnv, monkeypatch: pytest.MonkeyPatch,
) -> None:
    router = Router()
    window, task = await _two_batches(logged_in, router, monkeypatch)
    assert await status(logged_in) == await retry(logged_in) == 0
    key = await fail("period", task["period"])
    assert await status(logged_in) == 1
    async with session_scope() as db:
        (await db.get_one(Window, window)).archived = True
    assert await status(logged_in) == await retry(logged_in) == 0
    async with session_scope() as db:
        (await db.get_one(Window, window)).archived = False
    assert sorted(await asyncio.gather(retry(logged_in), retry(logged_in))) == [0, 1]
    async with session_scope() as db:
        revived = await db.get_one(OutboxEvent, key)
        assert revived.state == "pending" and revived.attempts == 0 and revived.payload == task
    assert await status(logged_in) == await retry(logged_in) == 0
    router.result = {"memories": [{
        "kind": "merge", "title": "夜里等车", "gist": "夜里改去天桥那边等车了。", "refs": ["e0", "e1"],
    }]}
    monkeypatch.setattr(worker, "_MEMORY_ROUTER", router)
    await worker.handle_memory_gist(task)
    assert (await logged_in.client.get(BASE)).json()["items"][0]["relation"] == "merge"
    async with session_scope() as db:
        root = await db.get_one(MemoryGistBatch, task["period"])
        assert root.version > task["version"]
        (await db.get_one(OutboxEvent, key)).state = "dead"
    assert await status(logged_in) == await retry(logged_in) == 0


async def test_recovery_rejects_an_older_death_and_a_superseded_generation(
    logged_in: TestEnv, monkeypatch: pytest.MonkeyPatch,
) -> None:
    _, task = await _two_batches(logged_in, Router(), monkeypatch)
    key = await fail("period", task["period"])
    async with session_scope() as db:
        older = await db.get_one(OutboxEvent, key)
        db.add(OutboxEvent(
            id="new_period", topic=TOPIC, state="done", subject_id=logged_in.subject_id,
            payload=task, forget_generation=older.forget_generation,
        ))
    assert await status(logged_in) == await retry(logged_in) == 0
    async with session_scope() as db:
        for name in (key, "new_period"):
            job = await db.get_one(OutboxEvent, name)
            job.state = "dead"
            job.forget_generation += 1
    assert await status(logged_in) == await retry(logged_in) == 0


async def test_retry_orphaned_scan_preserves_cursor_and_ignores_old_step(
    logged_in: TestEnv, monkeypatch: pytest.MonkeyPatch,
) -> None:
    from ling.domains.memory import gist_history
    from tests.integration.test_memory_gists import submit

    monkeypatch.setattr(gist_history, "PAGE", 1)
    window = await start(logged_in, mode="off")
    await submit(logged_in, window, "下雨之后在河边散步。")
    await _publish(logged_in, {"memory": {"gist_mode": "active"}})
    path = BASE + "/history"
    client = logged_in.client
    run = (await client.post(path, json={"action": "start"})).json()["run"]
    await worker.handle_memory_gist({"sweep": run, "step": 0})
    async with session_scope() as db:
        scan = await db.get_one(MemoryGistSweep, logged_in.subject_id)
        cursor = scan.cursor_id
        assert cursor and scan.queued == 1
        task = (await db.scalars(select(OutboxEvent).where(
            OutboxEvent.payload["sweep"].as_string() == run, OutboxEvent.payload["step"].as_integer() == 1,
        ))).one()
        task.state = "dead"
    assert await status(logged_in) == 1
    assert sorted(await asyncio.gather(retry(logged_in), retry(logged_in))) == [0, 1]
    assert await status(logged_in) == 0
    await worker.handle_memory_gist({"sweep": run, "step": 1})
    async with session_scope() as db:
        scan = await db.get_one(MemoryGistSweep, logged_in.subject_id)
        assert scan.cursor_id == cursor and scan.queued == 1 and scan.step == 2
    await worker.handle_memory_gist({"sweep": run, "step": 2})
    outcome = (await client.get(path)).json()
    assert outcome["state"] == "complete" and outcome["queued"] == 2
    assert await status(logged_in) == await retry(logged_in) == 0


@pytest.mark.parametrize("action", ["pause", "cancel"])
async def test_retry_respects_scanner_decisions(logged_in: TestEnv, action: str) -> None:
    await start(logged_in, mode="off")
    await _publish(logged_in, {"memory": {"gist_mode": "active"}})
    path = BASE + "/history"
    run = (await logged_in.client.post(path, json={"action": "start"})).json()["run"]
    await fail("sweep", run)
    assert await status(logged_in) == 1
    response = await logged_in.client.post(path, json={"action": action, "run": run})
    assert response.status_code == 200
    assert await status(logged_in) == await retry(logged_in) == 0


async def test_batch_status_matches_action(logged_in: TestEnv) -> None:
    await start(logged_in)
    batch = await latest()
    data = (await logged_in.client.get(BASE)).json()
    assert data["pending"] == 1 and await status(logged_in) == 0
    await fail("batch_id", batch["batch_id"])
    assert await status(logged_in) == 1
    assert await retry(logged_in) == 1
    assert await status(logged_in) == await retry(logged_in) == 0
