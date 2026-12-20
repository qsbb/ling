"""The battery model uses witnessed local context, without replaying earlier charges."""

from datetime import UTC, datetime, timedelta

import pytest

from ling.domains.activity.service import ActivityService
from ling.domains.persona.living_state import (
    LIVING_STATE_FILENAME,
    LivingPersonaState,
    LivingStateStore,
    update_social_battery,
)
from ling.infra.db import session_scope
from ling.infra.models import ActorEvent, Message, PresenceState, Turn
from ling.kernel.living_hooks import run_post_turn_metabolism
from ling.models.fake import FakeProvider
from ling.ports.model import ModelChunk
from ling.settings.user_preferences import save_user_timezone
from tests.integration.conftest import TestEnv
from tests.integration.test_audience_snapshot import _window

pytestmark = pytest.mark.w0_web
NOW = datetime(2030, 1, 2, 15, 0, tzinfo=UTC)


@pytest.mark.parametrize("zone,local_hour,activity_kind,prior", [
    ("UTC", 15, None, False),
    ("Asia/Tokyo", 0, None, False),
    ("UTC", 15, "work", False),
    ("UTC", 15, "sleep", False),
    ("UTC", 15, None, True),
])
async def test_current_context_drives_one_marginal_charge(
    logged_in: TestEnv, zone: str, local_hour: int, activity_kind: str | None, prior: bool,
):
    env = logged_in
    actor = env.settings.actor_id
    store = LivingStateStore(env.settings.data_dir / LIVING_STATE_FILENAME)
    store.save(LivingPersonaState(
        actor_id=actor, social_battery=0.4, updated_at=(NOW - timedelta(hours=2)).isoformat(),
    ))
    window = await _window(env)
    async with session_scope() as db:
        await save_user_timezone(db, subject_id=env.subject_id, raw=zone)
        service = ActivityService(db, actor_id=actor)
        activity = await service.propose(kind="work", origin="tool_receipt")
        start = NOW - timedelta(hours=1)
        await service.transition(activity.activity_id, "running", now=start)
        await service.observe(activity.activity_id, receipt_ref="fixture-focus", foreground=True, at=start)
        if activity_kind is None:
            await service.transition(activity.activity_id, "paused", now=start + timedelta(minutes=15))

        if activity_kind == "sleep":
            body = await db.get(PresenceState, actor) or PresenceState(actor_id=actor)
            body.body = {
                "mode": "sleep", "since": start.isoformat(),
                "until": (NOW + timedelta(minutes=5)).isoformat(),
            }
            db.add(body)

        # Ignore an old reply, a superseded attempt, a withdrawn reply and the current turn.
        for revision, key in enumerate(("old", "superseded", "withdrawn", "current", "recent"), start=1):
            db.add(Turn(
                id=key, client_turn_id=key, window_id=window, state="completed",
                attempt=2 if key == "superseded" else 1,
            ))
            if key == "recent" and not prior:
                continue
            occurred_at = NOW - timedelta(minutes=61 if key == "old" else 5)
            db.add(ActorEvent(
                id=f"event-{key}", actor_id=actor, persona_id=env.settings.persona_id,
                subject_id=env.subject_id, window_id=window, type="turn.completed",
                origin="model_inference", visibility="subject_private", occurred_at=occurred_at,
                causation_id=key, revision=revision,
            ))
            for index in range(2 if key == "recent" else 1):
                db.add(Message(
                    id=f"reply-{key}-{index}", window_id=window, turn_id=key,
                    role="actor", text="嗯。", state="completed", origin="model_inference",
                    created_at=occurred_at,
                    recalled_at=NOW if key == "withdrawn" else None,
                ))
    async with session_scope() as db:
        result = await run_post_turn_metabolism(
            session=db, data_dir=env.settings.data_dir, actor_id=actor, subject_id=env.subject_id,
            user_text="最近好吗？", reply_text="挺好的。", is_group=False, purge_open=False,
            turn_id="current", now=NOW,
        )
        assert result.state_updated and not result.errors
    observed = store.get(actor)
    assert observed is not None
    # Account for the marginal cost of this turn, not the cost of the whole hour again.
    expected = update_social_battery(
        0.4, elapsed_hours=2, local_hour=local_hour, current_activity=activity_kind,
        turns_in_burst=1 + int(prior),
    )
    if prior:
        expected += 0.4 - update_social_battery(0.4, elapsed_hours=0, turns_in_burst=1)
    assert observed.social_battery == pytest.approx(expected)


async def test_following_web_turn_uses_the_committed_exchange(logged_in: TestEnv, monkeypatch):
    env = logged_in
    window = await _window(env)
    store = LivingStateStore(env.settings.data_dir / LIVING_STATE_FILENAME)
    async with session_scope() as db:
        await save_user_timezone(db, subject_id=env.subject_id, raw="UTC")

    async def reply(self, request):
        yield ModelChunk(delta="我在听。")
        yield ModelChunk(done=True, finish_reason="stop")

    async def exchange(key):
        response = await env.client.post(
            f"/v1/sessions/{window}/turns", json={"client_turn_id": key, "text": "在吗？"},
        )
        assert response.status_code == 200 and "event: turn.completed" in response.text
        state = store.get(env.settings.actor_id)
        assert state and state.battery_source == "estimated"
        return state

    monkeypatch.setattr(FakeProvider, "stream", reply)
    first = await exchange("first")
    following = await exchange("second")
    end = datetime.fromisoformat(following.updated_at)
    elapsed = end - datetime.fromisoformat(first.updated_at)
    after_two = update_social_battery(
        first.social_battery, elapsed_hours=elapsed.total_seconds() / 3600,
        local_hour=end.hour, turns_in_burst=2,
    )
    paid = 1 - update_social_battery(1, elapsed_hours=0, turns_in_burst=1)
    assert following.social_battery == pytest.approx(after_two + paid)
