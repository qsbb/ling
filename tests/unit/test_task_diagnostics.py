"""Exercise worker entry points and the archived projections, not a second event builder."""

from __future__ import annotations

import logging
from datetime import datetime
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from ling import worker
from ling.api.routes import backup_restore, version
from ling.domains.media import jobs
from ling.domains.memory import consolidate, graph, providers, service
from ling.infra import db
from ling.infra.models import MemoryRow, OutboxEvent, utcnow
from ling.ops import diagnostics as diag
from ling.ops.event_archive import ArchiveHandler
from ling.ports.embedding import EmbeddingError

PRIVATE = "private-test-marker"


@pytest.fixture
def events():
    sink = ArchiveHandler("worker")
    logger = logging.getLogger("ling.diagnostics")
    old_level = logger.level
    logger.setLevel(logging.INFO)
    logger.addHandler(sink)
    try:
        yield lambda: [entry["payload"] for entry in sink.queue]
        assert sink.lost == 0
        assert PRIVATE not in repr(sink.queue)
    finally:
        logger.removeHandler(sink)
        logger.setLevel(old_level)


@pytest.fixture
def queue(monkeypatch, postgres_session_factory):
    monkeypatch.setattr(worker, "session_scope", postgres_session_factory.begin)
    monkeypatch.setattr(worker, "refresh_memory_router_if_stale", AsyncMock())
    return postgres_session_factory


async def test_claim_keeps_cause_but_assigns_one_attempt_per_lease(queue, monkeypatch, events):
    topic = "test.diagnostic"
    handler = AsyncMock(side_effect=[RuntimeError(PRIVATE), None])
    monkeypatch.setitem(worker.HANDLERS, topic, handler)
    with diag.scope(fresh=True) as caller:
        async with queue.begin() as session:
            session.add(OutboxEvent(id=PRIVATE, topic=topic, payload={"body": PRIVATE}))

    with diag.scope(fresh=True) as unrelated:
        assert await worker.drain_outbox(limit=1) == 0
        assert diag.current() == unrelated
        async with queue.begin() as session:
            row = await session.get(OutboxEvent, PRIVATE)
            assert row.state == "pending" and row.attempts == 1
            assert datetime.fromisoformat(events()[-1]["next_retry_at"]) == row.available_at
            row.available_at = utcnow()
        assert await worker.drain_outbox(limit=1) == 1
        assert diag.current() == unrelated

    entries = events()
    assert [e["outcome"] for e in entries] == ["started", "failed", "retrying", "started", "recovered"]
    assert {e["trace_id"] for e in entries} == {caller["trace_id"]}
    assert {e["operation_id"] for e in entries} == {caller["operation_id"]}
    assert {e["run_id"] for e in entries} == {diag.digest_ref(PRIVATE)}
    assert len({e["attempt_id"] for e in entries}) == 2
    assert all(e["owner_only"] for e in entries)
    assert entries[-1]["stage"] == "ack"
    assert "next_retry_at" not in entries[-1]


async def test_graph_failure_survives_successful_queue_ack(queue, monkeypatch, events):
    outcome = consolidate.ConsolidationOutcome(state="ok", reason=PRIVATE, groups_merged=1)
    monkeypatch.setattr(consolidate, "consolidate_night", AsyncMock(return_value=outcome))
    monkeypatch.setattr(graph, "build_memory_graph", AsyncMock(side_effect=RuntimeError(PRIVATE)))
    async with queue.begin() as session:
        session.add(OutboxEvent(id=PRIVATE, topic="memory.consolidate", payload={
            "actor_id": "actor_ling", "subject_id": PRIVATE, "sleep_date": "2026-12-01",
        }))
    assert await worker.drain_outbox(limit=1) == 1
    async with queue() as session:
        assert (await session.get(OutboxEvent, PRIVATE)).state == "done"
    entries = events()
    assert [(e["action"], e["outcome"]) for e in entries] == [
        ("outbox", "started"), ("memory_consolidate", "started"),
        ("memory_consolidate", "succeeded"), ("graph_rebuild", "started"),
        ("graph_rebuild", "failed"), ("outbox", "succeeded"),
    ]
    assert {e["operation_id"] for e in entries} == {diag.digest_ref(PRIVATE)}
    assert all(e["owner_only"] for e in entries)
    assert entries[-2]["code"] == "graph_rebuild_failed"


async def test_lease_reclamation_without_increment_and_dead_letter(queue, monkeypatch, events):
    topic = "test.reclaim"
    monkeypatch.setitem(worker.HANDLERS, topic, AsyncMock(side_effect=RuntimeError(PRIVATE)))
    async with queue.begin() as session:
        session.add(OutboxEvent(id=PRIVATE, state="in_flight", processed_by=PRIVATE,
                                topic=topic, attempts=worker.MAX_ATTEMPTS - 1, available_at=utcnow()))
    assert await worker.drain_outbox(limit=1) == 0
    async with queue() as session:
        assert (await session.get(OutboxEvent, PRIVATE)).state == "dead"
    entries = events()
    assert entries[0]["code"] == "lease_reclaimed"
    assert entries[0]["attempt"] == worker.MAX_ATTEMPTS
    assert entries[-1]["code"] == "retry_exhausted"
    assert entries[-1]["retryable"] is False
    assert not any("next_retry_at" in e for e in entries)


async def test_embedding_distinguishes_empty_failure_and_commit(queue, monkeypatch, events):
    monkeypatch.setattr(worker, "_published_config", AsyncMock(return_value=None))
    stub = SimpleNamespace(model_id="sample", embed=AsyncMock(side_effect=[
        EmbeddingError(PRIVATE), [[0.1, 0.2]], [[0.1, 0.2]],
    ]))
    monkeypatch.setattr(providers, "build_embedding", lambda *args, **kw: stub)
    await worker.handle_embedding_backfill({})
    assert events()[-1]["code"] == "no_candidates"
    assert not events()[-1]["called"]
    stub.embed.assert_not_awaited()
    async with queue.begin() as session:
        session.add(MemoryRow(id="mem_sample", subject_id="sample", kind="assertion",
                              text=PRIVATE, origin="user_statement", visibility="subject_private"))
    await worker.handle_embedding_backfill({})
    assert events()[-1]["code"] == "embedding_failed"
    with monkeypatch.context() as patch:
        patch.setattr(service, "store_embeddings", AsyncMock(side_effect=RuntimeError(PRIVATE)))
        with pytest.raises(RuntimeError):
            await worker.handle_embedding_backfill({})
        assert events()[-1]["code"] == "embedding_store_failed"
    await worker.handle_embedding_backfill({})
    assert events()[-1]["outcome"] == "succeeded"
    assert events()[-1]["stage"] == "store"
    assert all(e["owner_only"] for e in events())


async def test_stale_video_result_not_misreported_as_success(queue, monkeypatch, events):
    monkeypatch.setattr(db, "session_scope", queue.begin)
    monkeypatch.setattr(jobs, "commit_read_outcome", AsyncMock(side_effect=[False, True, True]))
    for state in [jobs.JobState.succeeded, jobs.JobState.unknown, jobs.JobState.succeeded]:
        await jobs._settle(call_id=PRIVATE, generation=1, outcome=jobs.ReadOutcome(
            state=state, error_code=PRIVATE, observed=PRIVATE,
        ))
    assert [e["outcome"] for e in events()] == ["skipped", "unknown", "succeeded"]
    assert events()[0]["code"] == "lease_lost"
    assert events()[1]["retryable"] is False


def test_maintenance_snapshots_are_independent_and_deduplicate_polls(events):
    key = diag.new_ref()
    jobs_to_read = [
        {"id": key, "status": "failed", "action": "create", "error": PRIVATE},
        {"id": diag.new_ref(), "status": "running", "action": "restore", "name": PRIVATE},
        {"id": PRIVATE, "action": "create", "status": "succeeded"},
    ]
    with diag.scope(fresh=True) as poll:
        backup_restore._observe_jobs(jobs_to_read)
        backup_restore._observe_jobs(jobs_to_read)
        version._observe_update_job({
            "request_id": key, "state": "failed_not_started", "stage": "verify",
            "failed_code": PRIVATE, "rollback": {"attempted": True, "verified": True},
            "still_on_old_version": False,
        })
    entries = events()
    assert [e["outcome"] for e in entries] == ["failed", "running", "failed", "unknown"]
    assert len({e["run_id"] for e in entries}) == 3
    assert all(e["trace_id"] != poll["trace_id"] and e["owner_only"] for e in entries)
    assert key not in repr(entries)


async def test_backup_acceptance_is_linked_to_distinct_host_result(tmp_path, events):
    channel = tmp_path / "backup-restore"
    (channel / "jobs").mkdir(parents=True)
    (channel / "worker.json").write_text("{}")
    settings = SimpleNamespace(update_requests_dir=tmp_path)
    with diag.scope(fresh=True):
        job = await backup_restore.queue_job(backup_restore.BackupJob(action="create"), None, settings)
    assert [e["outcome"] for e in events()] == ["queued"]
    backup_restore._observe_jobs([{**job, "status": "failed", "error": PRIVATE}])
    entries = events()
    assert [e["outcome"] for e in entries] == ["queued", "failed"]
    assert len({e["run_id"] for e in entries}) == 1
    assert job["id"] not in repr(entries)


def test_manual_acknowledgement_does_not_confirm_installed_version(events):
    version._observe_update_job({"request_id": diag.new_ref(), "state": "resolved"})
    version._observe_update_job({"request_id": diag.new_ref(), "state": "succeeded"})
    manual, installed = events()
    assert (manual["stage"], manual["outcome"]) == ("host_confirmation", "observed")
    assert "人工解除" in diag.description(manual)[0] and "成功" not in diag.description(manual)[0]
    assert installed["outcome"] == "succeeded" and "成功" in diag.description(installed)[0]


def test_update_rollback_needs_old_version_evidence(events):
    version._observe_update_job({
        "request_id": diag.new_ref(), "state": "failed_not_started", "stage": "verify",
        "rollback": {"attempted": True, "verified": True}, "still_on_old_version": True,
    })
    assert [(e["stage"], e["outcome"]) for e in events()] == [
        ("host_verify", "failed"), ("host_rollback", "recovered"),
    ]


def test_heartbeat_tracks_both_consumers_without_recording_each_poll(events):
    last = worker._poll_progress("main_poll", None)
    worker._poll_progress("main_poll", last)
    worker._poll_progress("media_poll", None)
    assert [e["stage"] for e in events()] == ["main_poll", "media_poll"]
