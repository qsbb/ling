"""No DB/socket: exercise real phone role prompt and serialized provider-bound input."""
from __future__ import annotations

import json
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from ling.domains.agenda.observation import ObservationRegistry, ObservationSource, OfferedFact
from ling.kernel import phone_attention as phone
from ling.kernel.attention_state import AttentionNow
from ling.kernel.visibility import GROUP_VISIBILITY
from ling.models.request_limits import estimate_input_tokens
from ling.ports.config import EffectiveConfig, ProfileBinding, ProviderConfig, ProviderModel


@pytest.mark.parametrize(("enabled", "paused", "tokens"), [
    (True, False, None), (True, False, 16384), (True, False, 1200), (True, True, None), (False, False, None),
])
async def test_phone_opening_receives_only_current_actor_observations(monkeypatch, enabled, paused, tokens):
    at = datetime(2026, 12, 18, 10, tzinfo=UTC)
    settings = SimpleNamespace(actor_id="self", autonomous_life_enabled=enabled,
                               agenda_observation_enabled=True)
    effective = EffectiveConfig(
        revision=1, persona_id="p", test_mode=True,
        providers={"p": ProviderConfig("p", "fake", models=(ProviderModel("a", context_window_tokens=tokens),))},
        profiles={"life.action": ProfileBinding("life.action", "p", "a")},
    )
    cfg = SimpleNamespace(effective=AsyncMock(return_value=effective))
    window = SimpleNamespace(id="private-window-id", actor_id="self", visibility=GROUP_VISIBILITY,
                             archived=False, contact_unavailable=False, trusted_instance_key=("onebot", "private"),
                             platform_account_ref="account", platform_reference="target")
    notice = phone.Notification(window.id, window.trusted_instance_key,
                                window.platform_account_ref, window.platform_reference, ("private-message-id",), at)
    row = SimpleNamespace(state="idle", next_look_at=None, opportunity=None, updated_at=at)
    schedule = SimpleNamespace(value=phone.ScheduleNow("reading", "private-title", at + timedelta(hours=1)))

    async def reserve(db, actor, turn, **kwargs):
        row.opportunity = {"scene": turn.scene, "key": turn.key, "claim": "private-token"}
        return phone.Reservation(actor, "private-token", turn, at + timedelta(minutes=5), at)

    monkeypatch.setattr(phone, "reserve", reserve)
    monkeypatch.setattr(phone, "priority_waiting", AsyncMock(return_value=False))
    monkeypatch.setattr(phone, "current_schedule", AsyncMock(return_value=("UTC", schedule)))
    monkeypatch.setattr(phone, "PersonaService", lambda *_: SimpleNamespace(get_or_none=AsyncMock(return_value=None)))
    monkeypatch.setattr(phone, "PresenceService", lambda *a, **k: SimpleNamespace(snapshot=AsyncMock(return_value=(
        SimpleNamespace(social_load=10, availability="available")
    ))))
    monkeypatch.setattr(phone, "_interest", AsyncMock(return_value=False))
    monkeypatch.setattr(phone, "current_worker_source", AsyncMock(return_value=True))
    monkeypatch.setattr(phone, "utcnow", lambda: at + timedelta(seconds=1))
    attention = AsyncMock(return_value=AttentionNow(version=("private-attention-id",)))
    monkeypatch.setattr(phone, "current_attention", attention)
    monkeypatch.setattr(phone, "autonomous_life_paused", AsyncMock(return_value=paused))

    fact = OfferedFact("private-key", "self", "作者观察", "v1", label="空余位置", value=0, required=True)
    other = OfferedFact("other-key", "other", "作者观察", "v1", text="other actor secret")
    optional = [OfferedFact(
        f"optional-{i}", "self", "作者观察", "v1", text=f"雨停以后留意{i}" + "书架上的信。" * 40,
    ) for i in range(8)]
    offered = [fact, other, *optional]
    requests = []

    async def read(request):
        requests.append(request)
        return offered

    registry = ObservationRegistry([ObservationSource("authored", "作者", read)])

    async def observe(_session, request, _settings):
        return await registry.observe(request)

    monkeypatch.setattr(phone, "read_observation", observe)

    serialized = []

    async def stream(_cfg, **kwargs):
        serialized.append(kwargs["messages"])
        chunk = SimpleNamespace(delta='{"action":"look","index":1}', done=True, finish_reason="stop",
                                kind="delta", provider_call_id=None, is_tool_event=lambda: False)
        yield chunk, phone.StreamOutcome(text=chunk.delta, finish_reason="stop")

    session = SimpleNamespace(
        commit=AsyncMock(),
        get=AsyncMock(side_effect=lambda cls, *a, **k: window if cls is phone.Window else row),
        scalars=AsyncMock(return_value=["private-message-id"]),
    )
    resume = AsyncMock()
    background = phone.PhoneChoices(resume)
    scheduler = AsyncMock()
    due, picked = await phone._choose(
        session, settings=settings, router=SimpleNamespace(stream=stream), config=cfg,
        notices=[notice], now=at, effective=effective, scheduler=scheduler, background=background,
    )
    assert due == [] and picked is None and background.busy
    scheduler.defer_claim.assert_awaited_once_with(window.id, now=at)
    session.commit.assert_awaited_once()
    assert background.task
    await background.task
    resume.assert_awaited_once()
    selected = resume.await_args.args[0]
    picked = selected.notice
    assert selected.status == "look" and picked and picked.window_id == window.id
    payload = serialized[0][1].content
    model = json.loads(payload)
    assert model["当前计划类别"] == "reading"
    assert "群通知" in model
    assert not any(secret in payload for secret in (
        "private-window-id", "private-message-id", "private-key", "private-token", "private-title", "other actor secret", "private-attention-id",
    ))
    assert await picked.authorized(session, settings.actor_id)
    if enabled and not paused:
        assert model["facts"][0]["value"] == 0 and "精力" not in model
        assert requests[0].mode == "phone" and requests[0].audience == "actor"
        assert requests[0].subject_id is None and requests[0].strict_time
        shown = {f["text"] for f in model["facts"] if "text" in f}
        assert shown and shown <= {o.text for o in optional}
        if tokens == 1200:
            assert len(shown) < len(optional)
            assert estimate_input_tokens(serialized[0]) <= 900
            skipped = next(item for item in optional if item.text not in shown)
            offered.remove(skipped)
            assert await picked.authorized(session, settings.actor_id)
        else:
            assert len(shown) == len(optional)
        visible = next(item for item in optional if item.text in shown)
        offered.remove(visible)
        assert not await picked.authorized(session, settings.actor_id)
        offered.append(visible)
        offered.remove(fact)
        assert not await picked.authorized(session, settings.actor_id)
        assert session.scalars.await_count == 2 + int(tokens == 1200)  # only successful checks read messages
        offered.append(fact)
    else:
        assert "facts" not in model and "精力" not in model and model["社交负担"] == 10 and not requests
    attention.return_value = AttentionNow(version=("different-activity",))
    assert not await picked.authorized(session, settings.actor_id)
    assert session.scalars.await_count == 2 + int(tokens == 1200)
