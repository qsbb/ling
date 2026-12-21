"""A mood label, its simulated state and a manual edit have different evidence."""

import json
from datetime import UTC, datetime

import pytest

from ling.domains.agenda.observation_sources import observe_agenda
from ling.domains.persona.living_state import (
    LIVING_STATE_FILENAME,
    LivingStateStore,
    SelfMoodAssessment,
)
from ling.infra.db import session_scope
from ling.kernel.living_hooks import run_post_turn_metabolism
from ling.kernel.scheduled_contact import _legacy_planning_situation
from ling.models.fake import FakeProvider
from ling.ports.model import ModelChunk
from tests.integration.conftest import TestEnv
from tests.integration.test_audience_snapshot import _window

pytestmark = pytest.mark.w0_web


async def _views(env: TestEnv) -> tuple[str, str, str]:
    settings = env.settings
    now = datetime.now(UTC)
    async with session_scope() as db:
        async def observed(mode, audience):
            result = await observe_agenda(
                db, settings=settings, actor_id=settings.actor_id, now=now,
                mode=mode, audience=audience, budget=1600,
                subject_id=env.subject_id if mode == "contact" else None,
            )
            return json.dumps(result.model_facts(), ensure_ascii=False)

        outline = await observed("outline", "actor")
        contact = await observed("contact", "actor")
        recipient = await observed("contact", "recipient")
        assert "社交电量" not in recipient and "自评" not in recipient
        legacy, private = await _legacy_planning_situation(
            db, settings.actor_id, now.date(), now, False, settings,
        )
        assert private
    return outline, contact, json.dumps(legacy, ensure_ascii=False)


async def _state(env: TestEnv):
    response = await env.client.get("/v1/living/state")
    assert response.status_code == 200
    assert "subject_moods" not in response.json()
    return response.json()


async def _assess(env: TestEnv, assessment: SelfMoodAssessment | None):
    updated = await run_post_turn_metabolism(
        session=None, data_dir=env.settings.data_dir, actor_id=env.settings.actor_id,
        subject_id=env.subject_id, is_group=False, purge_open=False,
        user_text="我今天开心", reply_text="我听着呢。", self_assessment=assessment,
    )
    assert updated.state_updated


async def test_real_turn_estimate_is_not_a_self_report(logged_in: TestEnv, monkeypatch):
    env = logged_in
    window = await _window(env)
    calls = []

    async def reply(self, request):
        if request.profile == "dialogue.fast":
            calls.append(request)
        yield ModelChunk(delta="我听着呢。")
        yield ModelChunk(done=True, finish_reason="stop")

    monkeypatch.setattr(FakeProvider, "stream", reply)
    response = await env.client.post(
        f"/v1/sessions/{window}/turns", json={"client_turn_id": "estimate", "text": "我今天不开心。"},
    )
    assert response.status_code == 200 and "event: turn.completed" in response.text and calls
    for view in await _views(env):
        assert "心情（程序估算）" in view and "社交电量（程序估算）" in view
        assert "自评" not in view and "我今天不开心" not in view
    state = await _state(env)
    assert state["mood_source"] == state["battery_source"] == "estimated"


async def test_equal_values_do_not_share_provenance(logged_in: TestEnv):
    env = logged_in
    await _assess(env, SelfMoodAssessment(0, 0, mood_label="平静", affect_global=True))
    for view in await _views(env):
        assert "心情（角色自评）" in view and "平静" in view
        assert "社交电量（程序估算）" in view
    assessed = await _state(env)
    assert assessed["mood_source"] == "self_assessment"
    assert assessed["battery_source"] == "estimated"

    # A relationship-specific assessment must not overwrite the shared label or source.
    await _assess(env, SelfMoodAssessment(0, 0, mood_label="仅甲知道的原委"))
    for view in await _views(env):
        assert "心情（角色自评）" in view and "仅甲知道的原委" not in view
    state = await _state(env)
    assert "仅甲知道的原委" not in str(state)
    assert state["mood_source"] == "self_assessment"

    patched = await env.client.patch("/v1/living/state", json={"mood_label": "平静"})
    assert patched.status_code == 200
    assert patched.json()["mood_source"] == "owner"
    assert patched.json()["battery_source"] == "estimated"
    for view in await _views(env):
        assert "心情（所有者设置）" in view and "社交电量（程序估算）" in view and "自评" not in view
    patched = await env.client.patch("/v1/living/state", json={"social_battery": state["social_battery"]})
    assert patched.json()["mood_source"] == patched.json()["battery_source"] == "owner"
    assert (await env.client.patch("/v1/living/state", json={"mood_source": "self_assessment"})).status_code == 422
    await _assess(env, SelfMoodAssessment(0, 0, affect_global=True))
    for view in await _views(env):
        assert "心情（所有者设置）" in view and "自评" not in view
    reset = await env.client.patch("/v1/living/state", json={"mood_label": None})
    assert reset.status_code == 200 and reset.json()["mood_source"] == "default"


async def test_old_or_missing_state_does_not_invent_a_source(logged_in: TestEnv):
    env = logged_in
    state = await _state(env)
    assert state["mood_source"] == state["battery_source"] == "default"
    store = LivingStateStore(env.settings.data_dir / LIVING_STATE_FILENAME)
    store.path.parent.mkdir(parents=True, exist_ok=True)
    store.path.write_text(json.dumps({
        "actor_id": env.settings.actor_id, "social_battery": 0.2, "mood_label": "平静",
    }))
    for view in await _views(env):
        assert "心情（来源不明）" in view and "社交电量（来源不明）" in view
        assert "自评" not in view
    legacy = await _state(env)
    assert legacy["mood_source"] == legacy["battery_source"] == "unknown"


@pytest.mark.parametrize("phrase,battery,manual", [(False, .85, False), (True, .85, False), (False, .15, False),
                                                   (True, .15, True)])
async def test_real_prompt_keeps_affect_independent_of_energy_and_style(
    logged_in: TestEnv, monkeypatch, phrase, battery, manual,
):
    from ling.domains.affect.service import AffectService

    env = logged_in
    window = await _window(env)
    calls = []
    store = LivingStateStore(env.settings.data_dir / LIVING_STATE_FILENAME)
    store.update(env.settings.actor_id, social_battery=battery,
                 soft_catchphrases=["小蘑菇来了"] if phrase else [])
    if manual:
        await env.client.patch("/v1/living/state", json={"mood_label": "还在惦记那场画展"})
    async with session_scope() as db:
        await AffectService(db, actor_id=env.settings.actor_id).nudge("curious", .86, decay_per_hour=0)

    async def reply(self, request):
        if request.profile == "dialogue.fast":
            calls.append(request)
        yield ModelChunk(delta="我听着呢。")
        yield ModelChunk(done=True, finish_reason="stop")

    monkeypatch.setattr(FakeProvider, "stream", reply)
    response = await env.client.post(
        f"/v1/sessions/{window}/turns", json={"text": "我不开心", "client_turn_id": "test-feeling"},
    )
    assert response.status_code == 200 and calls
    prompt = "\n".join(m.content for m in calls[0].messages if m.role == "system")
    assert ("小蘑菇来了" in prompt) == phrase
    assert ("社交电量偏低" in prompt) == (battery < .35)
    assert ("整体好奇" in prompt) != manual
    if manual:
        assert "还在惦记那场画展" in prompt
        assert (await _state(env))["mood_source"] == "owner"


async def test_owner_mood_is_private_even_for_owner_in_group(logged_in):
    from ling.kernel.materials import ChatScope, MaterialReader

    env = logged_in
    await env.client.patch("/v1/living/state", json={"mood_label": "惦记画展"})
    async with session_scope() as db:
        for group, sealed, purge, other, allowed in (
            (False, False, False, False, True), (True, False, False, False, False),
            (False, True, False, False, False), (False, False, True, False, False),
            (False, False, False, True, False),
        ):
            reader = MaterialReader(db, ChatScope(
                env.settings.actor_id, datetime.now(UTC), "other" if other else env.subject_id,
                "test", sealed, group, purge_open=purge, window_visibility="group_scope" if group else "subject_private",
            ))
            state = reader.living_state(env.settings.data_dir)
            assert bool(state and state.explicit_mood and await reader.is_owner_chat()) == allowed
