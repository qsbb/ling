"""从隔离进程查询真实空队列，再从 API 进程核对已提交的轮询证据。"""

import asyncio
import logging
import os
import signal
import subprocess
import sys
from datetime import datetime
from unittest.mock import AsyncMock

import pytest
from sqlalchemy import select

from ling import worker
from ling.infra import db
from ling.infra.models import ConsoleEvent

pytestmark = pytest.mark.w0_web


async def _run_worker(mode):
    from ling.kernel import onebot_intake, onebot_ipc
    from ling.kernel.work import runtime

    settings = worker.get_settings()
    assert settings.env == "test" and settings.test_mode and settings.db_search_path.startswith("t_")
    assert settings.database_url == os.environ["LING_TEST_DATABASE_URL"]
    worker.init_memory_router = AsyncMock()
    worker.wait_for_schema = AsyncMock(return_value=True)
    combined = mode == "combined"
    if combined:
        # 无关的启动任务不能给空队列投递工作或连接外部服务。
        worker.PERIODIC_JOBS = ()
        for name in ("recover_dangling_turns", "enqueue_maintenance", "enqueue_window_summaries",
                     "check_and_notify_alerts"):
            setattr(worker, name, AsyncMock())
        runtime.run, onebot_intake.run_sync, onebot_ipc.report_worker = AsyncMock(), AsyncMock(), AsyncMock()

    loop = asyncio.get_running_loop()
    signals = {}
    loop.add_signal_handler = signals.__setitem__
    expected = set(worker.MEDIA_CONSUMER_TOPICS)
    if combined:
        expected.add(None)  # 主循环排除媒体主题，不限定单一主题。
    scanned = []
    claim = worker.claim_next_outbox_event

    async def scan(*, only_topic, exclude_topics):
        item = await claim(only_topic=only_topic, exclude_topics=exclude_topics)
        scanned.append((only_topic, exclude_topics, item))
        if mode == "interrupted":
            raise asyncio.CancelledError
        if mode == "failed":
            loop.call_soon(signals[signal.SIGTERM])
            raise RuntimeError("incomplete poll")
        if {topic for topic, _, _ in scanned} == expected:
            # 在本次扫描返回后的下一次让出控制权时停机，不等待归档定时器。
            loop.call_soon(asyncio.current_task().cancel if mode == "cancel" else signals[signal.SIGTERM])
        return item

    worker.claim_next_outbox_event = scan
    worker.release_outbox_leases = AsyncMock(wraps=worker.release_outbox_leases)
    handlers = tuple(logging.getLogger().handlers)

    async def dispose():
        worker.release_outbox_leases.assert_awaited_once()
        assert tuple(logging.getLogger().handlers) == handlers
        assert not any(task.get_name() == "console-archive" for task in asyncio.all_tasks())
        await db.dispose_engine()

    worker.dispose_engine = AsyncMock(side_effect=dispose)
    entry = worker.run_forever if combined else worker.run_media_worker_forever
    task = asyncio.create_task(entry())
    if mode in ("cancel", "interrupted"):
        with pytest.raises(asyncio.CancelledError):
            await task
    else:
        await task
    worker.dispose_engine.assert_awaited_once()
    assert scanned and all(item is None for _, _, item in scanned)
    if mode not in ("failed", "interrupted"):
        assert {topic for topic, _, _ in scanned} == expected
    for topic, excluded, _ in scanned:
        assert excluded == (worker.MEDIA_EXCLUDED_FROM_MAIN_WORKER if topic is None else frozenset())


async def _check_evidence(client, expected):
    response = await client.get("/v1/health/assembly")
    assert response.status_code == 200, response.text
    processes = {p["id"]: p for p in response.json()["processes"]}
    async with db.independent_session_scope() as session:
        events = (await session.scalars(select(ConsoleEvent).where(
            ConsoleEvent.payload["stage"].as_string().in_(("main_poll", "media_poll")),
        ))).all()
    assert sorted((e.payload["process"], e.payload["stage"], e.payload["outcome"]) for e in events) == [
        ("worker", stage, outcome) for stage, outcome in sorted(expected.items())
    ]
    for lane in ("media", "main"):
        process = processes[f"worker.{lane}"]
        assert process["queue_state"] == "idle"
        stage = f"{lane}_poll"
        if expected.get(stage) == "running":
            assert process["evidence"] == "recent_poll"
            event = next(e for e in events if e.payload["stage"] == stage)
            assert datetime.fromisoformat(process["observed_at"]) == event.diag_time
        else:
            assert process["evidence"] == "unobserved"
            assert process["observed_at"] is None


@pytest.mark.parametrize(("mode", "expected"), [
    ("standalone", {"media_poll": "running"}),
    ("combined", {"media_poll": "running", "main_poll": "running"}),
    ("cancel", {"media_poll": "running"}),
    ("interrupted", {}),
    ("failed", {"media_poll": "failed"}),
])
async def test_worker_poll_archive(logged_in, mode, expected):
    await _check_evidence(logged_in.client, {})
    settings = logged_in.settings
    env = {k: v for k, v in os.environ.items() if k in ("PATH", "LANG", "PYTHONDONTWRITEBYTECODE")}
    env.update(
        PYTHONPATH="src:.", LING_ENV="test", LING_TEST_MODE="1", LING_DATA_DIR=str(settings.data_dir),
        LING_DB_SEARCH_PATH=logged_in.schema, LING_ROOT_KEY=settings.root_key,
        LING_DATABASE_URL=settings.database_url, LING_TEST_DATABASE_URL=settings.database_url,
    )
    result = await asyncio.to_thread(
        subprocess.run, [sys.executable, "-m", __name__, mode],
        env=env, stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True, timeout=30,
    )
    assert result.returncode == 0, result.stdout
    await _check_evidence(logged_in.client, expected)


if __name__ == "__main__":
    asyncio.run(_run_worker(sys.argv[1]))
