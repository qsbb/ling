"""An optional solitary reread uses a bounded private prompt, never a new message."""

import asyncio
import json
from datetime import timedelta

import pytest
from sqlalchemy import select

from ling import worker
from ling.domains.activity.service import ActivityService
from ling.infra.db import session_scope
from ling.infra.models import Message, RelationshipEvent, utcnow
from ling.models.router import StreamOutcome
from ling.ports.model import ModelChunk
from tests.integration.test_life_timeline import _insert_plan, _insert_segment
from tests.integration.test_relationship_reflection import _packet
from tests.integration.test_relationship_reflection import extractor as extractor

pytestmark = pytest.mark.w0_web


@pytest.mark.parametrize("action", ["reread", "rest", "revoked", "unchanged"])
async def test_role_chooses_whether_to_reconsider_and_cannot_revive_a_source(
    logged_in, extractor, monkeypatch, action,
):
    window = (await logged_in.client.post("/v1/sessions", json={"title": "校稿"})).json()["session_id"]
    packet = await _packet(logged_in, window, "我们一起看了河岸那段")
    extractor.answer = '[{"relationship":{"view":"我愿意请她校对"}}]'
    await worker.handle_memory_extract(packet)
    now = utcnow()
    plan_id = await _insert_plan(now.date())
    segment_id = await _insert_segment(
        plan_id, start_at=now - timedelta(minutes=1), end_at=now + timedelta(minutes=20), title="安静独处",
    )
    async with session_scope() as db:
        start = await ActivityService(db, actor_id=logged_in.settings.actor_id).start_for_segment(
            segment_id=segment_id, kind="rest", now=now,
        )
        ids = set(await db.scalars(select(Message.id)))
        before = (await db.scalars(select(RelationshipEvent).where(
            RelationshipEvent.kind == "subjective_view",
        ))).one()
    calls = []

    class Route:
        async def stream(self, config, *, profile, messages, **kwargs):
            prompt = "".join(m.content for m in messages)
            calls.append(profile)
            if profile == "life.action":
                assert "河岸" not in prompt and "请她校对" not in prompt
                if "reread" in prompt:
                    assert "action 取 act、rest 或 reread" in prompt and "action 取 act 或 rest" not in prompt
                if "reread" not in prompt:
                    answer = {"action": "rest"}
                else:
                    answer = {"action": "rest" if action == "rest" else "reread"}
            else:
                assert profile == "memory.extract" and "请她校对" in prompt and "河岸" in prompt
                if action == "revoked":
                    async with session_scope() as db:
                        row = await db.scalar(select(Message).where(Message.role == "user"))
                        row.recalled_at = utcnow()
                assert "不用打分" in prompt and "uncertainty" in prompt
                answer = {} if action == "unchanged" else {"relationship": "读稿时我也想听不同意见"}
            yield ModelChunk(delta=json.dumps(answer), done=True, finish_reason="stop"), StreamOutcome()

    monkeypatch.setattr(worker, "_MEMORY_ROUTER", Route())
    payload = {"source_activity_id": start.activity.activity_id}
    await asyncio.gather(*(worker.handle_activity_intent_consider(payload) for _ in range(2)))
    assert calls.count("memory.extract") == (0 if action == "rest" else 1)
    async with session_scope() as db:
        assert set(await db.scalars(select(Message.id))) == ids
        revisions = list(await db.scalars(select(RelationshipEvent).where(
            RelationshipEvent.kind == "subjective_view", RelationshipEvent.id != before.id,
        )))
        if action == "reread":
            [new] = revisions
            assert "不同意见" in new.note and new.weight == 0
            assert "reason:reread" in new.source_event_ids
            assert f"parent:{before.id}" in new.source_event_ids
        else:
            assert not revisions
