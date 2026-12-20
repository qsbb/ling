"""Retained group replies must keep their original audience across configuration changes."""

import hashlib
import json

import httpx
import pytest
from sqlalchemy import delete, select, text

from ling.capabilities.delivery import DeliveryService
from ling.contracts.errors import LingError
from ling.contracts.v1 import ErrorCode
from ling.domains.attention.participation import group_binding
from ling.domains.attention.service import speech_binding
from ling.domains.conversation.service import ConversationService
from ling.infra.db import independent_session_scope, session_scope
from ling.infra.models import (
    ConnectorConfigHead,
    ConnectorInstance,
    IdempotencyKey,
    Message,
    OneBotEffectAttempt,
    OneBotRecoveryReceiver,
    Operation,
    Window,
    WindowDialogueOverride,
    utcnow,
)
from ling.infra.platform_messages import ONEBOT_VIEW_SOURCE_SCOPE
from tests.integration.test_group_intention import room as room
from tests.integration.test_onebot_loop import CFG, GROUP, FakeOneBot
from tests.integration.test_platform_manual_send import _window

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


async def test_manual_group_send_stays_with_its_original_persona_without_a_turn(logged_in):
    sid = await _window(logged_in, FakeOneBot())
    async with session_scope() as db:
        window = await db.get(Window, sid)
        window.platform_account_ref = CFG.self_id
        if not await db.get(ConnectorInstance, window.trusted_instance_key):
            db.add(ConnectorInstance(scope="onebot", instance_id="default", display_name="测试实例"))
        await db.flush()
        expected = await speech_binding(db, window)
        assert expected
    response = await logged_in.client.post(
        f"/v1/sessions/{sid}/send", json={"client_message_id": "group-manual", "text": "群内发送"},
    )
    assert response.status_code == 200 and response.json()["state"] == "sent", response.text
    mid = response.json()["message_id"]
    async with session_scope() as db:
        row = await db.get(Message, mid)
        assert row.turn_id is None and not row.context_sources
        assert await _replies(db, window) == [mid]
        db.add(WindowDialogueOverride(
            window_id=sid, updated_by="tester", overrides={"persona_id": "new-persona"},
        ))
        await db.flush()
        assert await _replies(db, window) == []
        assert row.group_feedback_binding == expected


async def test_qqbot_reply_without_a_turn_cannot_borrow_a_replacement_account(room):
    async with session_scope() as db:
        window = await db.get(Window, room.id)
        window.channel = window.origin_scope = "qqbot"
        db.add(ConnectorInstance(scope="qqbot", instance_id="intent", display_name="测试实例"))
        await db.flush()
        expected = await speech_binding(db, window)
        assert expected
        item = await ConversationService(db).add_message(room.id, role="actor", text="群消息")
        assert await _replies(db, window) == [item.message_id]
    async with session_scope() as db:
        (await db.get(Window, room.id)).platform_account_ref = "100200302"
        await db.flush()
        assert await _replies(db, room) == []
        assert (await db.get(Message, item.message_id)).group_feedback_binding == expected


async def _manual_target(env, peer, *, bound=True):
    sid = await _window(env, peer)
    async with session_scope() as db:
        window = await db.get(Window, sid)
        window.platform_account_ref = CFG.self_id if bound else None
        if not bound:
            # Older views can still identify the receiver from the intake or original.
            await db.execute(delete(OneBotRecoveryReceiver).where(
                OneBotRecoveryReceiver.actor_id == window.actor_id,
                OneBotRecoveryReceiver.instance_id == window.origin_instance_id,
            ))
            await db.execute(delete(IdempotencyKey).where(
                IdempotencyKey.scope == ONEBOT_VIEW_SOURCE_SCOPE,
                IdempotencyKey.key.in_(select(Message.id).where(Message.window_id == sid)),
            ))
        if not await db.get(ConnectorInstance, window.trusted_instance_key):
            db.add(ConnectorInstance(scope="onebot", instance_id="default", display_name="测试实例"))
        await db.flush()
        original = await speech_binding(db, window)
        assert bool(original) == bound
        return window, original


async def _send(env, window, *, state="sent"):
    response = await env.client.post(
        f"/v1/sessions/{window.id}/send", json={"client_message_id": "manual-probe", "text": "第一场雪"},
    )
    assert response.status_code == 200 and response.json()["state"] == state, response.text
    return response.json()["message_id"]


async def _check_manual_history(env, peer, window, original, mid, *, visible):
    sent, = [item["body"] for item in peer.sent if item["action"] == "send_group_msg"]
    assert str(sent["group_id"]) == GROUP and sent["message"] == [{"type": "text", "data": {"text": "第一场雪"}}]
    listing = await env.client.get(f"/v1/sessions/{window.id}/messages")
    assert listing.status_code == 200, listing.text
    rows = [m for m in listing.json()["messages"] if m["role"] == "actor"]
    assert [(r["message_id"], r["text"], r["turn_id"]) for r in rows] == [(mid, "第一场雪", None)]
    async with independent_session_scope() as db:
        row = await db.get(Message, mid)
        current = await speech_binding(db, await db.get(Window, window.id))
        assert row.window_id == window.id and not row.context_sources
        assert await _replies(db, window) == ([mid] if visible else [])
        if original:
            assert row.group_feedback_binding == original
        else:
            assert current and row.group_feedback_binding not in (None, current)


@pytest.mark.parametrize("change", ["same", "persona", "account", "instance", "access", "scope", "bind"])
async def test_manual_history_uses_audience_before_platform_receipt(logged_in, change):
    class Peer(FakeOneBot):
        async def handler(self, request):
            result = await super().handler(request)
            if str(request.url).endswith("send_group_msg"):
                async with independent_session_scope() as db:
                    await db.execute(text("SET LOCAL lock_timeout = '2s'"))
                    target = await db.get(Window, window.id)
                    if change == "persona":
                        db.add(WindowDialogueOverride(
                            window_id=target.id, updated_by="tester", overrides={"persona_id": "later"},
                        ))
                    elif change == "account":
                        target.platform_account_ref = "100200302"
                    elif change == "bind":
                        source = await db.scalar(select(Message.id).where(
                            Message.window_id == target.id, Message.role == "user",
                        ))
                        assert source
                        db.add(IdempotencyKey(
                            id="late", scope=ONEBOT_VIEW_SOURCE_SCOPE, key=source, result_ref=f"{CFG.self_id}:original",
                        ))
                    elif change in ("instance", "access"):
                        scope = "onebot" if change == "instance" else "access"
                        db.add(ConnectorConfigHead(scope=scope, instance_id="default", generation=1))
                    elif change == "scope":
                        target.visibility = "window_private"
            return result

    peer = Peer()
    window, original = await _manual_target(logged_in, peer, bound=change != "bind")
    mid = await _send(logged_in, window)
    if change in ("same", "persona", "instance", "access", "bind"):
        assert await _send(logged_in, window) == mid
    await _check_manual_history(logged_in, peer, window, original, mid, visible=change == "same")
    if change == "same":
        async with session_scope() as db:
            result = await ConversationService(db, actor_id=window.actor_id).retract_message(
                window_ref=window.platform_reference, platform_message_id="9001",
                trusted_instance_key=window.trusted_instance_key,
            )
            assert result.message_ids == (mid,)
        assert await _send(logged_in, window) == mid
        async with independent_session_scope() as db:
            assert await _replies(db, window) == []
            assert (await db.get(Message, mid)).retracted_at
        assert sum(call["action"] == "send_group_msg" for call in peer.sent) == 1


@pytest.mark.parametrize("change", ["same", "persona", "legacy"])
async def test_late_manual_receipt_does_not_rebind_when_reassembled(logged_in, change):
    class Late(FakeOneBot):
        async def handler(self, request):
            result = await super().handler(request)
            if str(request.url).endswith("send_group_msg"):
                raise httpx.ReadTimeout("late")
            if str(request.url).endswith("get_group_msg_history"):
                return httpx.Response(200, json={"status": "ok", "retcode": 0, "data": {"messages": [{
                    "message_id": 9001, "message": "第一场雪", "group_id": int(GROUP),
                    "message_type": "group", "time": int(utcnow().timestamp()),
                    "sender": {"user_id": CFG.self_id},
                }]}})
            return result

    peer = Late()
    window, original = await _manual_target(logged_in, peer)
    assert await _send(logged_in, window, state="uncertain") is None
    async with session_scope() as db:
        assert await _replies(db, window) == []
        op, = await db.scalars(select(Operation).where(Operation.kind == "delivery"))
        assert op.state == "uncertain" and op.payload["window_ref"] == window.platform_reference
        if change == "legacy":
            # Pre-binding operations have a target and receipt, but no proof of the original persona.
            op.payload = {k: v for k, v in op.payload.items() if k in {
                "channel", "instance", "window_ref", "is_group", "chars", "media_count", "media_refs",
                "text_digest", "manual_window_id", "reply_plan", "part_ordinal",
            }}
        if change != "same":
            db.add(WindowDialogueOverride(
                window_id=window.id, updated_by="tester", overrides={"persona_id": "later"},
            ))
    async with session_scope() as db:
        result = await DeliveryService(db).reconcile(logged_in.app.state.onebot_connector, op.id)
        assert result.delivered and result.receipt.platform_message_id == "9001"
    mid = await _send(logged_in, window)
    assert await _send(logged_in, window) == mid
    await _check_manual_history(
        logged_in, peer, window, None if change == "legacy" else original, mid, visible=change == "same",
    )


@pytest.mark.parametrize("changed", [False, True])
async def test_recovered_manual_effect_survives_lost_request_transaction(logged_in, monkeypatch, changed):
    peer = FakeOneBot()
    window, original = await _manual_target(logged_in, peer)
    connector = logged_in.app.state.onebot_connector
    monkeypatch.setattr(connector, "_ling_instance_key", window.trusted_instance_key, raising=False)

    async def interrupt(*args, **kwargs):
        raise LingError(ErrorCode.conflict, "中断回执记录", status_code=409)

    with monkeypatch.context() as patch:
        patch.setattr(ConversationService, "add_message", interrupt)
        response = await logged_in.client.post(
            f"/v1/sessions/{window.id}/send", json={"client_message_id": "manual-probe", "text": "第一场雪"},
        )
        assert response.status_code == 409, response.text
    async with session_scope() as db:
        attempt, = await db.scalars(select(OneBotEffectAttempt))
        assert attempt.state == "confirmed" and not await db.get(Operation, attempt.operation_id)
        assert await _replies(db, window) == []
        if changed:
            db.add(WindowDialogueOverride(
                window_id=window.id, updated_by="tester", overrides={"persona_id": "later"},
            ))
    mid = await _send(logged_in, window)
    await _check_manual_history(logged_in, peer, window, original, mid, visible=not changed)
