"""Web turn composition: one real menu, restricted action, no external contact."""

from datetime import UTC, datetime, timedelta
from functools import partial
from types import SimpleNamespace

import httpx
import pytest

from ling.domains.agenda.contacts import Contact
from ling.domains.consent.service import ConsentService
from ling.infra.db import session_scope
from ling.infra.models import DayPlanRow, PresenceState, ProactiveOpportunity, Turn
from ling.infra.security import SecretBox
from ling.kernel import scheduled_contact
from ling.kernel.continuity_sharing import ContactContinuation, continuation_current
from ling.kernel.private_interaction import can_share_dialogue
from ling.kernel.turn import Initiative
from ling.models import openai_compatible
from ling.models.registry import ProviderRegistry
from ling.models.router import ModelRouter
from ling.settings.service import ConfigService
from ling.settings.window_policy import runtime_window_snapshot
from tests.integration.conftest import read_sse
from tests.integration.model_actions import with_action_code
from tests.integration.test_life_schedule_worker import ACTOR
from tests.integration.test_scheduled_contact import _prepare
from tests.integration.test_speech_routes import read, save
from tests.integration.test_tools_turn_wiring import _draft, _model_response, _publish

pytestmark = pytest.mark.w0_web


@pytest.mark.parametrize("scenario", ["select", "partial", "no_callback", "no_consent", "ordinary"])
async def test_web_turn_selects_the_live_menu_action_without_text_guessing(
    logged_in, monkeypatch, scenario,
):
    await _prepare(logged_in, monkeypatch)
    await _publish(logged_in, await _draft(logged_in, {
        "providers": [{
            "provider_id": "fixture", "kind": "openai_compatible", "base_url": "https://model.example.test/v1",
            "enabled": True, "extra": {"native_tools": False}, "models": [{"model_id": "fixture-chat"}],
        }],
        "dialogue": {"private_may_stay_silent": True, "tools_enabled": False},
    }))
    await save(
        logged_in.client, await read(logged_in.client),
        model_routing={"default_model": {"provider_id": "fixture", "model_id": "fixture-chat"}},
        profiles=[{"profile": role, "mode": "default"} for role in ("dialogue.fast", "life.action")],
    )

    now = datetime.now(UTC)
    plan_day = (now + timedelta(hours=8)).date()
    async with session_scope() as db:
        config = ConfigService(db, SecretBox(logged_in.settings), test_mode_default=True)
        snapshot = await runtime_window_snapshot(config, "a")
        assert can_share_dialogue(snapshot, "你好，我来了", snapshot.config.for_speech("message:web"))
        presence = await db.get(PresenceState, ACTOR)
        presence.energy, presence.social_load, presence.satiety, presence.settled_at = 95, 0, 90, now
        db.add(DayPlanRow(
            id="web-current-window", actor_id=ACTOR, plan_day=plan_day, revision=1, state="ready",
            timezone="Asia/Shanghai", window_start_at=now - timedelta(hours=6),
            window_end_at=now + timedelta(hours=18),
        ))
        await db.flush()
        context = await scheduled_contact.planning_reader(db, ACTOR, logged_in.settings)(
            plan_day, now, False, target_subject_id=logged_in.subject_id,
        )
        action = await context.register_window(
            now - timedelta(seconds=2), now + timedelta(minutes=15),
            Contact("p1", "重新确认之前的事情", "不可进入普通聊天的内部理由", None),
            plan_id="web-current-window", revision=1,
        )
        assert action
        if scenario == "no_consent":
            await ConsentService(db).revoke(subject_id=logged_in.subject_id, scope="proactive_contact")

    selected = scenario in {"select", "partial"}
    received = []
    callback_live = []
    replies = []

    async def capture(value: ContactContinuation):
        received.append(value)
        async with session_scope() as db:
            row = await db.get(ProactiveOpportunity, value.action_id)
            callback_live.append(row is not None and await continuation_current(
                db, row, now=datetime.now(UTC), turn=value,
            ))

        if value.express is not None:
            replies.append(await value.express(Initiative(wish="再确认一次时间")))

    logged_in.app.state.contact_continuation = None if scenario == "no_callback" else capture
    ordinary = "这是正常私聊正文。"
    observed = []

    def fake_response(request):
        import json

        body = json.loads(request.content)
        menu = "\n".join(
            message.get("content") for message in body["messages"]
            if message["role"] == "system" and isinstance(message.get("content"), str)
        )
        offered = "续接事项 c1" in menu
        observed.append((offered, menu))
        answer = "<<动作 {code} 续接事项 c1>>" if offered and selected else ordinary
        finish = "length" if not offered and scenario == "partial" else "stop"
        return _model_response(with_action_code({"content": answer}, body), finish)

    client = partial(httpx.AsyncClient, transport=httpx.MockTransport(fake_response))
    monkeypatch.setattr(openai_compatible, "httpx", SimpleNamespace(**(vars(httpx) | {"AsyncClient": client})))
    logged_in.app.state.router = ModelRouter(ProviderRegistry(lambda _: "fixture-model-key"))
    request = await logged_in.client.post(
        "/v1/sessions/a/turns", json={"client_turn_id": "real-contact-turn", "text": "你好，我来了"},
    )
    assert request.status_code == 200, request.text
    events = await read_sse(request)
    assert observed
    assert any(offered for offered, _ in observed) == (selected or scenario == "ordinary")
    assert all(str(action) not in menu and "不可进入普通聊天的内部理由" not in menu for _, menu in observed)
    async with session_scope() as db:
        from sqlalchemy import select

        turn = await db.scalar(select(Turn).where(Turn.window_id == "a", Turn.client_turn_id == "real-contact-turn"))
        assert turn is not None
    if selected:
        (choice,) = received
        assert isinstance(choice, ContactContinuation)
        assert (choice.action_id, choice.turn_id, choice.window_id, choice.subject_id) == (
            action, turn.id, "a", logged_in.subject_id,
        )
        assert callable(choice.express)
        (reply,) = replies
        assert reply is not None and reply.text == ordinary
        assert bool(reply.incomplete) == (scenario == "partial")
        assert [offered for offered, _ in observed] == [True, False]
        assert callback_live == [True]
        assert "续接事项" not in request.text
    else:
        assert not received
        assert any(name == "turn.completed" and data.get("message", {}).get("text") == ordinary for name, data in events)
