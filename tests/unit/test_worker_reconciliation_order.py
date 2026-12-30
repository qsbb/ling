"""Exercise the real serial worker with a gated generation and a deterministic clock."""

import asyncio
from contextlib import nullcontext
from dataclasses import replace
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import pytest

from ling import worker


async def test_diagnostic_lifecycle_preserves_worker_exceptions():
    with pytest.raises(RuntimeError, match="worker failed"):
        async with worker._provider_diagnostics():
            raise RuntimeError("worker failed")
    assert worker._PROVIDER_CHECK is None


async def test_diagnostics_follow_active_addresses_and_drop_retired_checks(monkeypatch):
    first = asyncio.Event()
    retired = asyncio.Event()
    closed = asyncio.Event()

    async def connect(host, port):
        if host == "slow.invalid":
            first.set()
            try:
                await asyncio.Event().wait()
            finally:
                retired.set()
        return None, SimpleNamespace(close=closed.set, wait_closed=AsyncMock())

    def config(*urls):
        return SimpleNamespace(providers={
            url: SimpleNamespace(base_url=url, enabled=enabled) for url, enabled in urls
        })

    connections = AsyncMock(side_effect=connect)
    monkeypatch.setattr(asyncio, "open_connection", connections)
    async with worker._provider_diagnostics():
        worker._PROVIDER_CHECK(config(("https://slow.invalid/api", True)))
        await asyncio.wait_for(first.wait(), timeout=2)
        worker._PROVIDER_CHECK(config(
            ("https://slow.invalid/api", False), ("https://disabled.invalid", False),
            ("http://example.invalid/v1", True), ("http://EXAMPLE.invalid:80/other", True),
            ("http://invalid:bad/v1", True),
        ))
        await asyncio.wait_for(closed.wait(), timeout=2)
        assert retired.is_set()
    assert [item.args for item in connections.await_args_list] == [
        ("slow.invalid", 443), ("example.invalid", 80),
    ]


@pytest.mark.parametrize("stopping", [False, True])
async def test_deferred_empty_or_stopping_never_starts_generation(monkeypatch, stopping):
    from ling.kernel.turn import CancelRegistry

    stop = asyncio.Event()
    claim = AsyncMock(return_value=None)
    refresh = AsyncMock()

    async def cleanup():
        if stopping:
            stop.set()
        return {"expired": 0, "requeued": 0, "failed": 0}

    monkeypatch.setattr(worker, "_recheck_deferred", AsyncMock())
    monkeypatch.setattr(worker, "_deferred_sweep_once", cleanup)
    monkeypatch.setattr(worker, "_claim_one_deferred", claim)
    monkeypatch.setattr(worker, "refresh_memory_router_if_stale", refresh)
    await worker.handle_deferred_reply_sweep({"_deferred_run": worker._DeferredRun(stop, CancelRegistry())})
    assert claim.await_count == (0 if stopping else 1)
    refresh.assert_not_awaited()


async def test_media_shutdown_during_preparation_never_claims(monkeypatch):
    stop = asyncio.Event()
    claim = AsyncMock(return_value=None)
    monkeypatch.setattr(worker, "refresh_memory_router_if_stale", AsyncMock(side_effect=stop.set))
    monkeypatch.setattr(worker, "reclaim_expired_outbox_leases", AsyncMock(return_value=0))
    monkeypatch.setattr(worker, "claim_next_outbox_event", claim)
    await asyncio.wait_for(worker._media_worker_loop(stop, poll_seconds=0.01), timeout=2)
    claim.assert_not_awaited()


@pytest.mark.parametrize("work", [False, True])
async def test_media_cycle_reclaims_once_and_visits_every_topic(monkeypatch, work):
    stop = asyncio.Event()
    topics = []
    reclaim = AsyncMock(return_value=0)
    refresh = AsyncMock()

    async def check(*, only_topic, **_):
        topics.append(only_topic)
        if work and len(topics) == 1:
            return worker.OutboxClaim("one", only_topic, {}, 0)
        if len(topics) == len(worker.MEDIA_CONSUMER_TOPICS):
            stop.set()

    monkeypatch.setattr(worker, "refresh_memory_router_if_stale", refresh)
    monkeypatch.setattr(worker, "reclaim_expired_outbox_leases", reclaim)
    run = AsyncMock(return_value=False)
    monkeypatch.setattr(worker, "_run_claim", run)
    monkeypatch.setattr(worker, "claim_next_outbox_event", check)
    await asyncio.wait_for(worker._media_worker_loop(stop, poll_seconds=0.01), timeout=2)
    assert tuple(topics) == worker.MEDIA_CONSUMER_TOPICS
    reclaim.assert_awaited_once()
    assert refresh.await_count == 1 + int(work)
    assert run.await_count == int(work)


async def test_due_receipts_have_priority_at_serial_boundaries(monkeypatch):
    clock = SimpleNamespace(now=1000.0)
    monkeypatch.setattr(worker, "time", SimpleNamespace(monotonic=lambda: clock.now))
    monkeypatch.setattr(worker, "init_engine", Mock())
    monkeypatch.setattr(worker, "get_settings", lambda: SimpleNamespace(env="test", phone_shadow_enabled=False))
    monkeypatch.setattr(asyncio.get_running_loop(), "add_signal_handler", Mock())
    for name in ("wait_for_schema", "recover_dangling_turns", "init_memory_router", "enqueue_maintenance",
                 "enqueue_window_summaries", "check_and_notify_alerts", "release_outbox_leases",
                 "dispose_engine", "_media_worker_loop"):
        monkeypatch.setattr(worker, name, AsyncMock(return_value=True))
    for path in ("onebot_intake.run_sync", "onebot_ipc.report_worker", "work.runtime.run"):
        monkeypatch.setattr(f"ling.kernel.{path}", AsyncMock())
    monkeypatch.setattr("ling.ops.event_archive.archive_events", lambda _: nullcontext())
    entered, release = asyncio.Event(), asyncio.Event()
    timeline = []

    async def slow(_):
        timeline.append("enter")
        entered.set()
        await release.wait()
        clock.now += worker.DELIVERY_RECONCILE_SECONDS
        timeline.append("leave")

    async def check(_):
        timeline.append("check")

    async def other(_):
        timeline.append("other")

    async def deferred(_):
        timeline.append("deferred")

    async def run_claim(claim):
        timeline.append(claim.event_id)
        clock.now += worker.DELIVERY_RECONCILE_SECONDS if claim.event_id == "first" else 0
        return True

    claims = [worker.OutboxClaim(key, "memory.archive", {}, 0) for key in ("first", "next")]
    monkeypatch.setattr(worker, "refresh_memory_router_if_stale", AsyncMock())
    monkeypatch.setattr(worker, "reclaim_expired_outbox_leases", AsyncMock(return_value=0))
    monkeypatch.setattr(worker, "_run_claim", run_claim)
    monkeypatch.setattr(worker, "claim_next_outbox_event", AsyncMock(side_effect=[*claims, asyncio.CancelledError]))
    replacements = {"delivery.reconcile": check, "attention.tick": slow, "deferred.reply.sweep": deferred}
    jobs = []
    for job in worker.PERIODIC_JOBS:
        run = replacements.get(job.topic, other)
        monkeypatch.setitem(worker.HANDLERS, job.topic, run)
        jobs.append(replace(job, run=run))
    monkeypatch.setattr(worker, "PERIODIC_JOBS", tuple(jobs))
    task = asyncio.create_task(worker.run_forever())
    try:
        await asyncio.wait_for(entered.wait(), timeout=3)
        during = timeline.copy()
    finally:
        release.set()
        await asyncio.wait_for(asyncio.gather(task, return_exceptions=True), timeout=3)
    assert during == ["check", "enter", "deferred"], timeline
    assert timeline[:6] == ["check", "enter", "deferred", "leave", "check", "other"]
    assert timeline.count("deferred") == 1
    assert timeline[-3:] == ["first", "check", "next"]
    assert timeline.count("check") == 3
    assert task.cancelled()
