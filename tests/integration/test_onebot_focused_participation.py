"""Run the ordinary-message pilot through the OneBot webhook and worker with a fake protocol peer."""

from __future__ import annotations

from dataclasses import replace

import pytest
from sqlalchemy import select

from ling import worker
from ling.domains.attention.focused import FOCUSED_PENDING
from ling.infra.db import session_scope
from ling.infra.models import Message, Operation, OutboxEvent, Turn, Window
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


@pytest.mark.usefixtures("enabled_group_replies")
@pytest.mark.parametrize(("mode", "choice", "sent_action", "late"), [
    ("shadow", '{"action":"speak","focus":1}', None, False),
    ("on", '{"action":"speak","focus":1}', "send_group_msg", False),
    ("on", '{"action":"react","focus":1}', "set_msg_emoji_like", False),
    ("on", '{"action":"react","focus":1}', None, True),
    ("on", '{"action":"speak","focus":1}', None, True),
])
async def test_focused_participation_real_entrypoint(logged_in, monkeypatch, mode, choice, sent_action, late):
    fake = FakeOneBot()
    connector = _install(logged_in, fake)
    await _bind(logged_in)

    def body(event_id, text, speaker=QQ_USER):
        return _event_body(
            message_type="group", group_id=int(GROUP), message_id=event_id, user_id=int(speaker),
            message=text, raw_message=text,
        )

    # Create the trusted group window before turning it on; old pending chat is
    # not part of the pilot. Give the bootstrap only a very old stale message.
    initial = (await _post(logged_in, body(801, "很早之前的聊天"))).json()
    assert initial["accepted"], initial
    async with session_scope() as session:
        window = await session.scalar(select(Window).where(Window.channel == "onebot"))
        assert window.trusted_instance_key is not None
        window_id = window.id
        old = await session.scalar(select(Message).where(Message.window_id == window_id, Message.role == "user"))
        old.attention_state = "seen"
        old.handled_as = "ignored"
    settings = replace(
        logged_in.settings, onebot_focused_group_windows=frozenset({window_id}), onebot_focused_group_mode=mode,
    )
    monkeypatch.setattr(logged_in.app.state, "settings", settings)
    monkeypatch.setattr(worker, "get_settings", lambda: settings)

    async def connector_for(window):
        assert window.id == window_id and window.trusted_instance_key is not None
        return connector

    profiles: list[tuple[str, str]] = []

    class Router:
        async def stream(self, config, *, profile, messages, **kwargs):
            profiles.append((profile, "\n".join(m.content for m in messages)))
            text = choice if profile == "dialogue.group" else "青桐街那家关了？"
            yield ModelChunk(delta=text), StreamOutcome()
            yield ModelChunk(done=True), StreamOutcome(text=text)

    monkeypatch.setattr(worker, "_connector_for_window", connector_for)
    monkeypatch.setattr(worker, "_MEMORY_ROUTER", Router())

    first = (await _post(logged_in, body(802, "青桐街那家店关了"))).json()
    other = (await _post(logged_in, body(803, "今晚去开黑", speaker="20003"))).json()
    assert first["decision"] == other["decision"] == "deferred_attention"
    before = len(fake.sent)
    async with session_scope() as session:
        input_rows = (await session.scalars(select(Message).where(
            Message.window_id == window_id, Message.handled_reason == FOCUSED_PENDING,
        ).order_by(Message.sequence))).all()
        assert [row.text for row in input_rows] == ["青桐街那家店关了", "今晚去开黑"]
        first_subject = input_rows[0].sender_subject_id
        assert first_subject and first_subject != input_rows[1].sender_subject_id

    if late:
        from ling.capabilities.delivery import DeliveryService

        original = DeliveryService.deliver
        async def change_before_send(self, *args, **kwargs):
            update = (await _post(logged_in, body(804, "看错了，那家还在。"))).json()
            assert update["decision"] == "deferred_attention"
            return await original(self, *args, **kwargs)

        monkeypatch.setattr(DeliveryService, "deliver", change_before_send)

    await worker.handle_attention_tick({})
    if not late:
        await worker.handle_attention_tick({})
    actual = [entry for entry in fake.sent[before:] if entry["action"] != "get_group_member_info"]
    assert [entry["action"] for entry in actual] == ([sent_action] if sent_action else [])
    assert len([prompt for profile, prompt in profiles if profile == "dialogue.group"]) == 1
    async with session_scope() as session:
        if late:
            assert await session.scalar(select(Message.attention_state).where(
                Message.text == "看错了，那家还在。",
            )) == "unseen"
            return
        first_row = await session.get(Message, input_rows[0].id)
        assert first_row.handled_as == {
            None: "pending", "send_group_msg": "replied", "set_msg_emoji_like": "reacted",
        }[sent_action]
        operation = await session.scalar(select(Operation).where(Operation.subject_id == first_subject))
        if sent_action is not None:
            assert operation is not None
        if sent_action == "set_msg_emoji_like":
            assert str(actual[0]["body"]["message_id"]) == "802"
        if sent_action == "send_group_msg":
            turn = await session.scalar(select(Turn).where(Turn.client_turn_id.like("focus_%")))
            assert turn is not None
            assert "青桐街" in str(actual[0]["body"])
            assert all("很早之前的聊天" not in prompt for _, prompt in profiles)
            assert await session.scalar(select(OutboxEvent).where(
                OutboxEvent.topic.in_(("memory.extract", "relationship.update")),
                OutboxEvent.subject_id == first_subject,
            )) is None
