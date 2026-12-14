"""A real OneBot webhook -> attention worker -> admin diagnostic read, with fake QQ peer."""

from __future__ import annotations

from dataclasses import replace

import pytest
from sqlalchemy import select

from ling import worker
from ling.infra.db import session_scope
from ling.infra.models import Message, Window
from ling.models.router import StreamOutcome
from ling.ports.model import ModelChunk
from tests.integration.test_onebot_loop import (
    GROUP,
    QQ_USER,
    FakeOneBot,
    _bind,
    _event_body,
    _install,
    _post,
)


@pytest.mark.parametrize(("mode", "delivery", "choice", "fail", "status", "reason", "sent"), [
    ("on", False, "speak", False, "rule_skip", "group_reply_delivery_disabled", None),
    ("shadow", True, "speak", False, "rule_skip", "group_focus_shadow", None),
    ("on", True, "speak", False, "delivered", "delivery_confirmed", 1),
    ("on", True, "speak", True, "send_failed", "delivery_not_confirmed", 0),
    ("on", True, "react", False, "delivered", "delivery_confirmed", 1),
    ("on", True, "pass", False, "model_silence", "model_chose_silence", None),
])
async def test_group_poll_publishes_only_selected_delivery(
    logged_in, monkeypatch, mode, delivery, choice, fail, status, reason, sent,
):
    fake = FakeOneBot(fail_after=1 if fail else None)
    connector = _install(logged_in, fake)
    await _bind(logged_in)

    def event(message_id, text, speaker=QQ_USER):
        return _event_body(
            message_type="group", group_id=int(GROUP), message_id=message_id, user_id=int(speaker),
            message=text, raw_message=text,
        )

    initial = await _post(logged_in, event(810, "boot fixture"))
    assert initial.json()["accepted"] is True
    async with session_scope() as session:
        window = await session.scalar(select(Window).where(Window.channel == "onebot"))
        assert window and window.trusted_instance_key
        window_id = window.id
        boot = await session.scalar(select(Message).where(Message.window_id == window_id, Message.role == "user"))
        boot.attention_state = "seen"
    settings = replace(
        logged_in.settings, onebot_focused_group_windows=frozenset({window_id}), onebot_focused_group_mode=mode,
    )
    monkeypatch.setattr(logged_in.app.state, "settings", settings)
    monkeypatch.setattr(worker, "get_settings", lambda: settings)

    from tests.integration.conftest import publish_group_reply_delivery

    await publish_group_reply_delivery(logged_in, enabled=delivery)

    async def connector_for(window):
        assert window.id == window_id
        return connector

    class Router:
        async def stream(self, config, *, profile, messages, **kwargs):
            text = (
                '{"action":"' + choice + '","focus":1}'
                if profile == "dialogue.group" else "那家店关了吗？"
            )
            yield ModelChunk(delta=text), StreamOutcome()
            yield ModelChunk(done=True), StreamOutcome(text=text)

    monkeypatch.setattr(worker, "_connector_for_window", connector_for)
    monkeypatch.setattr(worker, "_MEMORY_ROUTER", Router())

    first = await _post(logged_in, event(811, "那家店关了"))
    assert first.json()["decision"] == "deferred_attention"
    first_trace = (await logged_in.client.get("/v1/logs/inbound")).json()["items"][0]
    assert first_trace["current"]["status"] == "waiting"
    second = await _post(logged_in, event(812, "今晚去开黑", speaker="20003"))
    assert second.json()["decision"] == "deferred_attention"
    second_trace = (await logged_in.client.get("/v1/logs/inbound")).json()["items"][0]
    assert second_trace["id"] != first_trace["id"]
    assert second_trace["current"]["status"] == "waiting"

    await worker.handle_attention_tick({})
    await worker.handle_attention_tick({})  # No resend on a later empty tick.
    snapshot = await logged_in.client.get("/v1/logs/inbound")
    assert snapshot.status_code == 200, snapshot.text
    by_id = {item["id"]: item for item in snapshot.json()["items"]}
    selected = by_id[first_trace["id"]]
    assert [phase["status"] for phase in selected["history"]][-1] == "waiting"
    assert selected["current"]["status"] == status
    assert selected["current"]["reason"] == reason
    assert selected["current"].get("parts_sent") == sent
    assert selected["current"].get("parts_total") == (None if sent is None else 1)
    if not delivery:
        assert selected["current"]["settings"] == [
            {"key": "dialogue.group_reply_delivery_enabled", "source": "global", "value": False}
        ]
    other = by_id[second_trace["id"]]["current"]
    assert other["status"] == ("model_silence" if choice == "pass" else "rule_skip")
    assert other["reason"] == ("model_chose_silence" if choice == "pass" else "group_poll_not_selected")
    assert "parts_sent" not in other and "turn_id" not in other
    assert len(fake.sent) == (0 if sent is None else 1)
    assert "那家店关了" not in snapshot.text and "今晚去开黑" not in snapshot.text
    panel = await logged_in.client.get("/v1/onebot/instances/default/recovery")
    assert panel.is_success
    participation = panel.json()["participation"]
    assert participation["mode"] == ("choice" if delivery else "muted")
    # Most recent message was not selected. Never borrow the first message's delivery.
    assert participation["last"]["status"] == other["status"]
