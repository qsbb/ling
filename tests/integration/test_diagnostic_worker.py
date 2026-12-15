"""A real worker interpreter must see the request through PostgreSQL, even if the job fails."""

import asyncio
import os
import sys

import pytest
from sqlalchemy import select

from ling.domains.identity.service import IdentityService
from ling.infra.db import session_scope
from ling.infra.models import OutboxEvent

_WORKER = """
import asyncio
import os
from unittest.mock import AsyncMock

from ling import worker
from ling.config import get_settings
from ling.domains.memory import purge
from ling.infra.db import dispose_engine, init_engine
from ling.logging_setup import setup_logging
from ling.ops.event_archive import archive_events

async def main():
    settings = get_settings()
    assert settings.test_mode and settings.db_search_path.startswith("t_")
    assert settings.database_url.endswith("/ling_test")
    setup_logging(role="worker")
    if os.environ["FAIL_PURGE"] == "yes":
        purge._clear_subject_read_observations = AsyncMock(side_effect=RuntimeError("private_failure"))
    init_engine(settings)
    try:
        async with archive_events("worker"):
            assert await worker.drain_outbox(limit=1, only_topic="memory.purge") == 1
    finally:
        await dispose_engine()

asyncio.run(main())
"""


@pytest.mark.parametrize("fail", [False, True])
async def test_api_to_worker_ack_is_not_business_outcome(logged_in, fail):
    env = logged_in
    client = env.client
    response = await client.post("/v1/memory/forget")
    assert response.status_code == 200 and response.json()["state"] == "pending"
    trace = response.headers["X-Trace-Id"]
    async with session_scope() as session:
        job = (
            await session.scalars(select(OutboxEvent).where(OutboxEvent.topic == "memory.purge"))
        ).one()
        assert job.diag_trace == trace
        operation = job.diag_operation
        assert operation and operation != trace
        job_id = job.id
    child_env = {
        k: v for k, v in os.environ.items() if k in ("PATH", "LANG", "PYTHONDONTWRITEBYTECODE")
    }
    child_env.update(
        LING_ROOT_KEY=env.settings.root_key,
        LING_DB_SEARCH_PATH=env.schema,
        LING_DATABASE_URL=env.settings.database_url,
        LING_TEST_DATABASE_URL=env.settings.database_url,
        LING_DATA_DIR=str(env.settings.data_dir),
        LING_ENV="test",
        LING_TEST_MODE="1",
        PYTHONPATH="src:.",
        FAIL_PURGE="yes" if fail else "no",
    )
    proc = await asyncio.create_subprocess_exec(
        sys.executable,
        "-c",
        _WORKER,
        env=child_env,
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.STDOUT,
    )
    try:
        async with asyncio.timeout(30):
            output, _ = await proc.communicate()
            assert proc.returncode == 0, output.decode()
    finally:
        if proc.returncode is None:
            proc.kill()
            await proc.wait()
    status = await client.get("/v1/memory/purge/status")
    assert status.json()["items"][0]["state"] == ("failed" if fail else "done")
    url = "/v1/logs/diagnostics"
    async with asyncio.timeout(10):
        while True:
            result = await client.get(url, params={"operation_id": operation})
            assert result.status_code == 200
            rows = result.json()["items"]
            if {r["process"] for r in rows} == {"api", "worker"}:
                break
            await asyncio.sleep(0.1)
    assert len({r["service_instance_id"] for r in rows}) == 2
    assert {r["trace_id"] for r in rows} == {trace}
    assert {r["operation_id"] for r in rows} == {operation}
    assert all(
        marker not in result.text
        for marker in (
            "private_failure",
            env.subject_id,
            job_id,
            response.json()["tombstone_id"],
            "记忆已清除",
        )
    )
    assert any(r["action"] == "outbox" and r["outcome"] == "succeeded" for r in rows)
    (business,) = [r for r in rows if r["action"] == "memory_purge"]
    assert business["outcome"] == ("failed" if fail else "succeeded")
    assert business["task"] == "memory.purge"
    assert business["run_id"] and business["call_id"] and business["attempt_id"]
    async with session_scope() as session:
        await IdentityService(session).create_user(
            username="admin_ops", password="ops-password", role="admin"
        )
    await client.post("/v1/auth/login", json={"username": "admin_ops", "password": "ops-password"})
    admin = await client.get(url, params={"operation_id": operation})
    assert admin.status_code == 200
    assert not any(r["process"] == "worker" for r in admin.json()["items"])
