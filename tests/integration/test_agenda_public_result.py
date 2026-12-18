"""From the actual owner-approved broadcast receipts to optional private Web delivery."""

from __future__ import annotations

import json
from datetime import UTC, datetime, timedelta

import pytest
from sqlalchemy import select

from ling import worker
from ling.domains.conversation.service import ConversationService
from ling.domains.memory.self_timeline import SelfTimelineService
from ling.infra.db import session_scope
from ling.infra.models import (
    ActivityRow,
    Message,
    Operation,
    ProactiveOpportunity,
    SelfExperienceRow,
)
from ling.models.router import StreamOutcome
from ling.ports.model import ModelChunk
from tests.integration.test_agenda_original_expression import SECRET, _environment
from tests.integration.test_life_schedule_worker import ACTOR
from tests.integration.test_livestream import (
    CUSTOM,
    ROOM_CONFIG,
    RUNS,
    SOURCE,
    SOURCE_TOKEN,
    TOKEN,
    comment,
    peer_client,
    stage_body,
)
from tests.integration.test_proactive_dispatch_policy import _publish_dialogue
from tests.integration.test_scheduled_contact import _clock, _sent

pytestmark = pytest.mark.w0_web
RECEIPT = "舞台和平台均已确认结束"
OUT = "我刚结束了一场公开直播。"


async def _public_broadcast(logged_in, monkeypatch, cut=None):
    await _environment(logged_in, monkeypatch)
    await _publish_dialogue(logged_in, {"quiet_start_minute": 0, "quiet_end_minute": 0})
    # A familiar, authorized original window. Its earlier conversation was
    # about a different topic and will never be read into either model call.
    async with session_scope() as db:
        prior = await ConversationService(db, actor_id=ACTOR).add_message(
            "b", role="user", sender_subject_id="friend", text="上周的公车改站了吗？",
        )
        conversation = await db.get_one(Message, prior.message_id)
        conversation.created_at = datetime.now(UTC) - timedelta(hours=3)
        conversation.attention_state, conversation.seen_at = "seen", datetime.now(UTC) - timedelta(hours=2)
    configured = await logged_in.client.put(
        f"{CUSTOM}/bili-live", json={**ROOM_CONFIG, "obs_control": True, "token": SOURCE_TOKEN},
    )
    assert configured.status_code == 200, configured.text
    opened = await logged_in.client.post(RUNS, json={
        "connector_id": "bili-live", "mode": "preview" if cut == "preview" else "broadcast",
    })
    assert opened.status_code == 201, opened.text
    run_id = opened.json()["id"]
    if cut == "preview":
        return datetime.now(UTC)
    async with (
        peer_client(logged_in, headers={"Authorization": f"Bearer {TOKEN}"}) as stage,
        peer_client(logged_in, headers={"Authorization": f"Bearer {SOURCE_TOKEN}"}) as source,
    ):
        async def status(**changes):
            response = await stage.post(f"{SOURCE}/stage", json=stage_body(run_id, **changes))
            assert response.status_code == 200, response.text
            return response.json()["action"]

        assert await status() == "start"
        assert await status(obs_active=True, control="started") == "hold"
        response = await source.post(f"{SOURCE}/events", json=comment(
            run_id, event_id="source-started", kind="live_start",
        ))
        assert response.json() == {"status": "accepted"}
        assert await status(obs_active=True, control="started") == "ready"
        response = await source.post(f"{SOURCE}/events", json=comment(run_id, text=SECRET))
        assert response.json()["status"] == "accepted"
        assert (await logged_in.client.post(f"{RUNS}/{run_id}/stop")).status_code == 200
        assert await status(obs_active=True) == "stop"
        assert await status(control="stopped") == "hold"
        if cut == "missing_platform_stop":
            return datetime.now(UTC)
        response = await source.post(f"{SOURCE}/events", json=comment(
            run_id, event_id="source-ended", kind="live_end",
        ))
        assert response.json() == {"status": "accepted"}
        assert await status() == "hold"
    async with session_scope() as db:
        shelf = SelfTimelineService(db, actor_id=ACTOR)
        (experience, activity), = await shelf.library_records(allow_actor_private=False)
        assert experience.visibility == activity.visibility == "public"
        assert activity.source_event_ids == [run_id]
        if cut == "experience_private":
            stored = await db.get_one(SelfExperienceRow, experience.id)
            stored.visibility = "actor_private"
        elif cut == "activity_private":
            stored = await db.get_one(ActivityRow, activity.id)
            stored.visibility = "actor_private"
        return activity.ended_at + timedelta(seconds=2)


class _ResultRouter:
    def __init__(self):
        self.calls = []

    async def stream(self, _config, *, messages, **_kwargs):
        body = json.loads(messages[-1].content)
        self.calls.append("\n".join(message.content for message in messages))
        if body.get("mode") == "contact":
            assert body["releasable_topic"]["kind"] == "verified_public_result"
            answer = {"decision": "draft", "ref": "c1", "based_on": [], "reason": "考虑分享", "topic": "s1"}
        else:
            assert body["topic_kind"] == "verified_public_result"
            answer = {"decision": "draft", "text": OUT}
        text = json.dumps(answer, ensure_ascii=False)
        yield ModelChunk(delta=text), StreamOutcome()
        yield ModelChunk(done=True, finish_reason="stop"), StreamOutcome(text=text)


async def test_verified_public_broadcast_from_real_api_through_ordinary_web_dispatch(logged_in, monkeypatch):
    due = await _public_broadcast(logged_in, monkeypatch)
    model = _ResultRouter()
    monkeypatch.setattr(worker, "_MEMORY_ROUTER", model)
    _clock(monkeypatch, due)
    await worker.handle_scheduled_contact({})
    await worker.handle_scheduled_contact({})
    assert len(model.calls) == 2
    assert all(RECEIPT in wire and SECRET not in wire and "公车改站" not in wire for wire in model.calls)
    assert await _sent() == [("b", OUT)]
    async with session_scope() as db:
        row, = list(await db.scalars(select(ProactiveOpportunity)))
        assert row.target_window_id == "b" and json.loads(row.reason)["v"] == 4


@pytest.mark.parametrize("cut", ["preview", "missing_platform_stop", "experience_private", "activity_private"])
async def test_public_broadcast_requires_both_stop_receipts_and_dual_public_rows(logged_in, monkeypatch, cut):
    due = await _public_broadcast(logged_in, monkeypatch, cut=cut)
    model = _ResultRouter()
    monkeypatch.setattr(worker, "_MEMORY_ROUTER", model)
    _clock(monkeypatch, due)
    await worker.handle_scheduled_contact({})
    assert not model.calls and not await _sent()
    async with session_scope() as db:
        assert not list(await db.scalars(select(ProactiveOpportunity)))


async def test_verified_broadcast_receipt_lost_between_draft_and_handoff(logged_in, monkeypatch):
    from ling.kernel.scheduled_contact import collect_independent_contact_opportunities

    due = await _public_broadcast(logged_in, monkeypatch)
    model = _ResultRouter()
    monkeypatch.setattr(worker, "_MEMORY_ROUTER", model)
    _clock(monkeypatch, due)
    async with session_scope() as db:
        await collect_independent_contact_opportunities(db, settings=worker.get_settings(), now=due)
    await worker.handle_proactive_draft({})
    assert len(model.calls) == 2
    async with session_scope() as db:
        stop = await db.scalar(select(Operation).where(Operation.kind == "livestream.stop"))
        stop.state = "uncertain"
    await worker.handle_proactive_dispatch({})
    assert not await _sent()
    async with session_scope() as db:
        row, = list(await db.scalars(select(ProactiveOpportunity)))
        assert row.state == "rejected" and not row.delivery_operation_id and row.draft_text is None
