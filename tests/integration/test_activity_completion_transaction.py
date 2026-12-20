"""The companion's last receipt, activity and self-experience share a transaction."""

import pytest
from sqlalchemy import select

from ling.domains.activity.service import ActivityService, InvalidTransition
from ling.domains.intent.service import IntentService
from ling.domains.memory.self_timeline import SelfTimelineService, dedupe_key_for
from ling.infra.db import session_scope
from ling.infra.models import ActivityRow, DesktopTaskRow, SelfExperienceRow, utcnow
from tests.integration.test_desktop_tasks import NOTE, _claim, _queue, _report
from tests.integration.test_desktop_tasks import linked as linked


@pytest.mark.parametrize("from_intent", [True, False])
async def test_verified_receipt_retries_after_timeline_rollback(linked, logged_in, monkeypatch, from_intent):
    owner, companion = linked
    actor = logged_in.settings.actor_id
    await _queue(owner)
    task = await _claim(companion)
    key = (actor, task["id"])
    # Seed the two legal origins of a running life task. Exercise the actual
    # companion route, including its final commit and duplicate rejection.
    async with session_scope() as db:
        record = await db.get(DesktopTaskRow, key)
        record.source = "life"
        if from_intent:
            intent = await IntentService(db, actor_id=actor).propose(
                kind="act", goal="核对草稿", source_kind="event", source_ref="writing",
                visibility="actor_private",
            )
            service = ActivityService(db, actor_id=actor)
            activity = await service.accept_intent(intent, now=utcnow())
            record.intent_id = intent.intent_id
            await service.transition(activity.removeprefix("activity:"), "running")

    for step in ("opened", "written"):
        assert await _report(companion, task, step)
    async with session_scope() as db:
        aid = (await db.get(DesktopTaskRow, key)).activity_id
        assert aid and bool((await db.get(ActivityRow, aid)).intent_id) == from_intent

    real_record = SelfTimelineService.record_completed_activity
    calls = []

    async def fail_after_insert(service, activity_id):
        result = await real_record(service, activity_id)
        assert result and activity_id == aid
        calls.append(result)
        raise RuntimeError("timeline interrupted")

    with monkeypatch.context() as patch:
        patch.setattr(SelfTimelineService, "record_completed_activity", fail_after_insert)
        with pytest.raises(RuntimeError, match="timeline interrupted"):
            await _report(companion, task, "verified", readback=NOTE)
    assert len(calls) == 1

    facts = select(SelfExperienceRow).where(SelfExperienceRow.dedupe_key == dedupe_key_for(aid))
    async with session_scope() as db:
        record = await db.get(DesktopTaskRow, key)
        assert (record.state, record.step) == ("running", "written")
        row = await db.get(ActivityRow, aid)
        assert row.state == "running" and not row.completion_evidence
        assert row.attention["receipt_ref"].endswith(":written")
        assert not (await db.scalars(facts)).all()

    assert await _report(companion, task, "verified", readback=NOTE)
    assert not await _report(companion, task, "verified", readback=NOTE)
    async with session_scope() as db:
        record = await db.get(DesktopTaskRow, key)
        assert (record.state, record.step) == ("succeeded", "verified")
        row = await db.get(ActivityRow, aid)
        assert row.state == "completed" and row.completion_evidence.startswith("kind=observed;")
        assert row.attention["receipt_ref"].endswith(":verified")
        fact = (await db.scalars(facts)).one()
        assert fact.actor_id == actor and fact.origin == "tool_receipt"
        assert fact.source_event_ids == [f"activity:{aid}", "evidence:observed"]


async def test_missing_intent_settlement_cannot_leave_an_unrecorded_completion(logged_in):
    actor = logged_in.settings.actor_id
    async with session_scope() as db:
        intent = await IntentService(db, actor_id=actor).propose(
            kind="act", goal="核对草稿", source_kind="event", source_ref="writing",
            visibility="actor_private",
        )
        service = ActivityService(db, actor_id=actor)
        aid = (await service.accept_intent(intent, now=utcnow())).removeprefix("activity:")
        await service.transition(aid, "running")
        with pytest.raises(InvalidTransition, match="经历和通知承诺"):
            await service.transition(aid, "completed", completion_evidence="已核对", evidence_kind="observed")
    async with session_scope() as db:
        row = await db.get(ActivityRow, aid)
        assert row.state == "running" and not row.completion_evidence and row.ended_at is None
        assert row.origin == "model_inference"
