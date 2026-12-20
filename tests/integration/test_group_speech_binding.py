"""Retained group replies must keep their original audience across configuration changes."""

import hashlib
import json

import pytest
from sqlalchemy import select

from ling.domains.attention.participation import group_binding
from ling.domains.attention.service import speech_binding
from ling.domains.conversation.service import ConversationService
from ling.infra.db import session_scope
from ling.infra.models import (
    ConnectorConfigHead,
    ConnectorInstance,
    IdempotencyKey,
    Message,
    Window,
    WindowDialogueOverride,
)
from ling.infra.platform_messages import ONEBOT_VIEW_SOURCE_SCOPE
from tests.integration.test_group_intention import room as room

pytestmark = pytest.mark.w0_web


def _old_proof(window, receiver):
    # The original stored format, independent of both current producers.
    identity = (window.actor_id, window.persona_id, window.subject_id, window.platform_identity,
                window.platform_account_ref, window.connector_window_ref)
    fields = (window.id, ("onebot", "intent"), identity, window.persona_id, receiver,
              None, None, None, None, None)
    return hashlib.sha256(json.dumps(fields, sort_keys=True).encode()).hexdigest()


async def _replies(db, room):
    history = await ConversationService(db).messages_for_prompt(room.id)
    return [item.message_id for item in history if item.role == "actor"]


@pytest.mark.parametrize("change", ["none", "persona", "receiver", "disabled", "access", "scope", "original"])
async def test_legacy_and_new_group_proofs_recheck_the_same_live_audience(room, change):
    expected = _old_proof(room, "100200301")
    async with session_scope() as db:
        source = await db.get(Message, "a")
        source.turn_id = "turn"
        db.add(Message(
            id="previous", role="actor", window_id=room.id, sequence=4, text="旧回复",
            turn_id="turn", group_feedback_binding=expected,
        ))
        await db.flush()
        reply = await ConversationService(db).add_message(room.id, role="actor", text="新回复", turn_id="turn")
        stored = await db.get(Message, reply.message_id)
        assert stored.group_feedback_binding == expected and stored.context_sources == ["message:a"]
    async with session_scope() as reader:
        current = await reader.get(Window, room.id)
        assert await speech_binding(reader, current) == expected
        assert await group_binding(reader, current, room.persona_id) == (expected, room.persona_id)
        assert await group_binding(reader, current, "other") is None
        assert await _replies(reader, room) == ["previous", reply.message_id]
        async with session_scope() as writer:
            window = await writer.get(Window, room.id)
            if change == "persona":
                writer.add(WindowDialogueOverride(
                    window_id=room.id, updated_by="tester", overrides={"persona_id": "new-persona"},
                ))
            elif change == "receiver":
                window.platform_account_ref = "100200302"
            elif change == "disabled":
                (await writer.get(ConnectorInstance, ("onebot", "intent"))).enabled = False
            elif change == "access":
                writer.add(ConnectorConfigHead(scope="access", instance_id="default", generation=1))
            elif change == "scope":
                window.visibility = "window_private"
            elif change == "original":
                source = await writer.get(Message, "a")
                source.memory_hidden_at = source.created_at
        # Recheck even with a window already present in this session's identity map.
        allowed = ["previous", reply.message_id] if change == "none" else []
        assert await _replies(reader, room) == allowed
    async with session_scope() as db:
        assert await _replies(db, room) == allowed
        assert list(await db.scalars(select(Message.group_feedback_binding).where(
            Message.role == "actor",
        ))) == [expected, expected]


async def test_previous_view_receiver_proof_survives_rollback_and_is_not_rebound(room):
    async with session_scope() as db:
        (await db.get(Window, room.id)).platform_account_ref = None
        db.add(IdempotencyKey(
            id="receiver", scope=ONEBOT_VIEW_SOURCE_SCOPE, key="a", result_ref="100200301:original",
        ))
    async with session_scope() as db:
        window = await db.get(Window, room.id)
        proof = _old_proof(window, "100200301")
        assert await speech_binding(db, window) == proof
        reply = await ConversationService(db).add_message(room.id, role="actor", text="撤销", turn_id="retry")
        assert await _replies(db, room) == [reply.message_id]
        await db.rollback()
    async with session_scope() as db:
        assert await _replies(db, room) == []
        reply = await ConversationService(db).add_message(room.id, role="actor", text="保留", turn_id="retry")
        assert (await db.get(Message, reply.message_id)).group_feedback_binding == proof
        assert await _replies(db, room) == [reply.message_id]
    async with session_scope() as db:
        db.add(IdempotencyKey(
            id="latest", scope=ONEBOT_VIEW_SOURCE_SCOPE, key="b", result_ref="100200302:current",
        ))
        await db.flush()
        assert await _replies(db, room) == []
        assert (await db.get(Message, reply.message_id)).group_feedback_binding == proof


async def test_new_unverified_reply_cannot_gain_a_later_account(room):
    async with session_scope() as db:
        window = await db.get(Window, room.id)
        window.platform_account_ref = None
        assert await speech_binding(db, window) is None
        await ConversationService(db).add_message(room.id, role="actor", text="未能核实", turn_id="unbound")
    async with session_scope() as db:
        window = await db.get(Window, room.id)
        window.platform_account_ref = "100200302"
        assert await speech_binding(db, window)
        current = await ConversationService(db).add_message(room.id, role="actor", text="核实后", turn_id="bound")
        assert await _replies(db, room) == [current.message_id]


async def test_pre_binding_replies_still_need_an_available_group(room):
    async with session_scope() as db:
        db.add(Message(
            id="legacy", role="actor", window_id=room.id, sequence=4, text="旧版回话",
            turn_id="before-bindings", group_feedback_binding=None,
        ))
        await db.flush()
        assert await _replies(db, room) == ["legacy"]
        (await db.get(ConnectorInstance, ("onebot", "intent"))).enabled = False
        assert await _replies(db, room) == []
        assert (await db.get(Message, "legacy")).group_feedback_binding is None
