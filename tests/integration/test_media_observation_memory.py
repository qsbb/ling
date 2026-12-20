"""Preserve media ownership, evidence and expiry semantics across the archive boundary."""

from datetime import timedelta

import pytest
from sqlalchemy import select

from ling import worker
from ling.domains.audience import visibility_set
from ling.domains.consent.service import ConsentService
from ling.domains.media.jobs import video_digest
from ling.domains.memory.service import MemoryService
from ling.infra.db import session_scope
from ling.infra.models import MediaEvidenceRow, MediaReadJob, MemoryRow, Message, utcnow
from ling.kernel.media_sediment import sediment_expired_evidence
from ling.settings.service import published_memory_policy
from tests.integration.test_audience_snapshot import _snapshot, _window
from tests.integration.test_media_sediment import _add_evidence, _sedimented


async def _evidence(
    e, window, at, key, *, hours=0, source=True, origin="human", kind="video", description=None
):
    eid = await _add_evidence(
        subject_id=e.subject_id,
        window_id=window,
        description=description or f"雨棚边的青鸟 {key}",
        kind=kind,
        description_origin=origin,
        source_event_id=f"source-{key}" if source else None,
    )
    async with session_scope() as db:
        row = await db.get_one(MediaEvidenceRow, eid)
        row.created_at = row.updated_at = at - timedelta(days=1)
        row.expires_at = at + timedelta(hours=hours)
    return eid


async def _recall(e, window):
    audience = await _snapshot(e, window)
    async with session_scope() as db:
        result = await MemoryService(db).recall(
            subject_id=e.subject_id,
            query="雨棚边的青鸟",
            audience=audience,
            visibility_allow=visibility_set(audience),
            record_log=False,
        )
        return [hit.memory_id for hit in result.hits]


async def test_media_expiry_retry_and_source_revocation(logged_in):
    e = logged_in
    actor = e.settings.actor_id
    left, right = await _window(e), await _window(e)
    now = utcnow()
    past = await _evidence(e, left, now, "past", hours=-4, kind="image")
    soon = await _evidence(e, right, now, "soon", hours=24)
    await _evidence(e, left, now, "missing", source=False)
    await _evidence(e, left, now, "fresh", hours=25)
    await _evidence(e, left, now, "model", origin="model_inference")
    failed = await _evidence(e, left, now, "failed")
    async with session_scope() as db:
        (await db.get_one(MediaEvidenceRow, failed)).describe_failed_at = now
        (await db.get_one(MediaEvidenceRow, past)).visibility = "subject_private"
        policy = await published_memory_policy(db)
    async with session_scope() as db:
        outcome = await sediment_expired_evidence(db, actor_id=actor, now=now)
        assert (outcome.scanned, outcome.written, outcome.skipped, outcome.already) == (3, 2, 1, 0)
    rows = {row.value: row for row in await _sedimented(e.subject_id)}
    assert set(rows) == {past, soon}
    for key, window, label, scope in [
        (past, left, "past", "subject_private"),
        (soon, right, "soon", "window_private"),
    ]:
        row = rows[key]
        assert row.kind == "assertion" and row.turn_id == f"media:{key}"
        assert row.visibility == "window_private" and row.source_visibility == scope
        assert row.source_window_id == window and row.source_event_ids == [f"source-{label}"]
        assert row.origin == "external_observation" and row.confidence == 0.6
        assert row.retention_days == policy.max_retention_days
        assert f"青鸟 {label}" in row.text
    assert await _recall(e, left) == [rows[past].id]
    assert await _recall(e, right) == [rows[soon].id]
    async with session_scope() as db:
        assert await MemoryService(db).retract(
            rows[past].id, reason="withdrawn", subject_id=e.subject_id
        )
    async with session_scope() as db:
        replay = await sediment_expired_evidence(db, actor_id=actor, now=now)
        assert (replay.written, replay.already, replay.skipped) == (0, 2, 1)
    assert await _recall(e, left) == []
    assert await _recall(e, right) == [rows[soon].id]
    async with session_scope() as db:
        await ConsentService(db).revoke(subject_id=e.subject_id, scope="media.inbound")
    assert await _recall(e, right) == []
    async with session_scope() as db:
        await ConsentService(db).grant(subject_id=e.subject_id, scope="media.inbound")
    async with session_scope() as db:
        revoked = await sediment_expired_evidence(db, actor_id=actor, now=now)
        assert revoked.scanned == 0 and not revoked.did_something
    assert await _recall(e, right) == []
    assert {r.id for r in await _sedimented(e.subject_id)} == {r.id for r in rows.values()}


async def test_archive_and_evidence_rollback_together(logged_in):
    e = logged_in
    now = utcnow()
    win = await _window(e)
    eid = await _evidence(e, win, now, "rollback", kind="image")
    with pytest.raises(RuntimeError, match="abort archive"):
        async with session_scope() as db:
            row = await db.get_one(MediaEvidenceRow, eid)
            row.description = "仅事务中可见"
            await db.flush()
            outcome = await sediment_expired_evidence(db, actor_id=e.settings.actor_id, now=now)
            assert outcome.written == 1
            memory = await db.scalar(select(MemoryRow).where(MemoryRow.value == eid))
            assert "仅事务中可见" in memory.text
            assert not await _sedimented(e.subject_id)
            raise RuntimeError("abort archive")
    assert not await _sedimented(e.subject_id)
    async with session_scope() as db:
        assert "青鸟" in (await db.get_one(MediaEvidenceRow, eid)).description
    await worker.handle_memory_archive({})
    await worker.handle_memory_archive({})
    (row,) = await _sedimented(e.subject_id)
    assert row.value == eid and "青鸟" in row.text
    assert await _recall(e, win) == [row.id]


async def test_hidden_source_never_starts_or_replays_a_media_memory(logged_in):
    e = logged_in
    now = utcnow()
    win = await _window(e)
    accepted = await _evidence(e, win, now, "approved", kind="image")
    hidden = await _evidence(e, win, now, "withdrawn", kind="image")
    async with session_scope() as db:
        for eid in (accepted, hidden):
            db.add(
                Message(
                    id=eid,
                    role="user",
                    window_id=win,
                    sender_subject_id=e.subject_id,
                    retracted_at=now if eid == hidden else None,
                )
            )
            (await db.get_one(MediaEvidenceRow, eid)).source_event_id = f"message:{eid}"
    await worker.handle_memory_archive({})
    (record,) = await _sedimented(e.subject_id)
    assert record.value == accepted and record.source_event_ids == [f"message:{accepted}"]
    assert await _recall(e, win) == [record.id]
    async with session_scope() as db:
        (await db.get_one(Message, accepted)).memory_hidden_at = now
    assert not await _recall(e, win)
    async with session_scope() as db:
        replay = await sediment_expired_evidence(db, actor_id=e.settings.actor_id, now=now)
        assert replay.scanned == 0
    assert [row.id for row in await _sedimented(e.subject_id)] == [record.id]


@pytest.mark.parametrize("status", ["cover", "verified", "changed"])
async def test_video_description_preserves_observed_extent(logged_in, status):
    e = logged_in
    now = utcnow()
    win = await _window(e)
    eid = await _evidence(e, win, now, "caption", description="青鸟停在屋檐")
    if status != "cover":
        async with session_scope() as db:
            row = await db.get_one(MediaEvidenceRow, eid)
            db.add(
                MediaReadJob(
                    call_id="read-video",
                    actor_id=row.actor_id,
                    subject_id=row.subject_id,
                    evidence_id=eid,
                    result_ref=eid,
                    window_id=win,
                    state="succeeded",
                    result_digest=video_digest(row),
                    completed_at=now,
                    authorization_ref=f"{row.subject_id}:{row.consent_revision}",
                    request_key="test-video",
                    tool_version="test",
                )
            )
            if status == "changed":
                row.media_ref = "file:replaced.mp4"
    async with session_scope() as db:
        outcome = await sediment_expired_evidence(db, actor_id=e.settings.actor_id, now=now)
        assert outcome.written == 1
    (record,) = await _sedimented(e.subject_id)
    assert "青鸟停在屋檐" in record.text
    assert "看完" not in record.text and "看过一个视频" not in record.text
    if status == "verified":
        assert "视频预览" in record.text
    else:
        assert "视频描述" in record.text and "预览" not in record.text


async def test_memory_acceptance_requires_a_source_and_non_inferred_observation(logged_in):
    from dataclasses import replace

    from ling.domains.media.sediment import expiring_observations
    from ling.domains.memory.media import accept_media_observation

    e = logged_in
    now = utcnow()
    win = await _window(e)
    eid = await _evidence(e, win, now, "sample", kind="image")
    async with session_scope() as db:
        (item,) = await expiring_observations(db, actor_id=e.settings.actor_id, now=now)
        assert item.evidence_id == eid
        service = MemoryService(db)
        assert (
            await accept_media_observation(service, replace(item, source_event_id=None))
            == "skipped"
        )
        inferred = replace(item, description_origin="model_inference")
        assert await accept_media_observation(service, inferred) == "skipped"
        assert await accept_media_observation(service, item) == "written"
        assert await accept_media_observation(service, item) == "already"
    (row,) = await _sedimented(e.subject_id)
    assert row.value == eid and row.source_event_ids == [item.source_event_id]
