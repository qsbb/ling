"""同一历史群窗口不授予实例处理另一实例同号消息的权限。"""
from __future__ import annotations

import json
import time

import pytest
from sqlalchemy import select

from ling.domains.conversation.service import PLATFORM_MESSAGE_ID_SCOPE, ConversationService
from ling.infra.db import session_scope
from ling.infra.group_identity import current_group
from ling.infra.models import IdempotencyKey, Message, Window
from tests.integration.test_connector_runtime_multi_acceptance import (
    SELF_ID,
    USER_ID,
    _bind,
    _chat,
    _event,
    _pair,
    _post,
    _save,
)
from tests.integration.test_connector_runtime_multi_acceptance import (
    protocol_wire as protocol_wire,
)
from tests.integration.test_group_routing import _change
from tests.integration.test_instance_policy_runtime import _publish_global_policy

pytestmark = [pytest.mark.w0_web, pytest.mark.usefixtures("enabled_group_replies")]
GROUP = 100200330
REFERENCE = f"shared:group:{GROUP}"
WINDOW = "shared_legacy_group"
MID = 71801


async def _ready(env, monkeypatch, *, shared=True):
    runtime = await _pair(env, "onebot")
    enabled = await _save(env, "onebot", "alpha", {"LING_ONEBOT_SUPPORTS_GROUP": True}, generation=1)
    assert enabled.status_code == 202, enabled.text
    await _bind(env, "onebot")
    chat = await _chat(env, monkeypatch)
    if not shared:
        return chat
    # 两个已认证入口报告同一窗口，保留协议自身生成的账号、事件号与消息号。
    for instance_id in ("alpha", "bravo"):
        connector = runtime.connector("onebot", instance_id)
        original = connector.normalize_inbound

        def normalize(payload, _original=original):
            return _original(payload).model_copy(update={"window_ref": REFERENCE})

        monkeypatch.setattr(connector, "normalize_inbound", normalize)

    async with session_scope() as session:
        session.add(Window(
            id=WINDOW, actor_id=env.settings.actor_id, persona_id="persona_ling",
            subject_id=env.subject_id, channel="onebot", title=REFERENCE,
            visibility="group_scope", origin_status="unknown", origin_manually_bound=True,
            message_count=1,
        ))
        await session.flush()
        session.add(Message(id="old", window_id=WINDOW, role="user", text="旧记录", sequence=1))
        session.add(IdempotencyKey(
            id="old_mapping", scope=PLATFORM_MESSAGE_ID_SCOPE, key="old", result_ref=str(MID),
        ))
    return chat


def _message(name, *, mention):
    body = json.loads(_event("onebot", name, message_id=MID))
    body.update(message_type="group", group_id=GROUP, sub_type="normal")
    if mention:
        body["message"] = [
            {"type": "at", "data": {"qq": SELF_ID}},
            {"type": "text", "data": {"text": name}},
        ]
    return json.dumps(body).encode()


async def _send(env, name, body):
    response = await _post(env, "onebot", name, body)
    assert response.status_code == 200 and response.json()["accepted"] is True, response.text
    return response.json()


async def _recall(env, name):
    return await _send(env, name, json.dumps({
        "time": int(time.time()), "self_id": int(SELF_ID), "post_type": "notice",
        "notice_type": "group_recall", "message_id": MID,
        "user_id": int(USER_ID), "group_id": GROUP,
    }).encode())


async def _users():
    async with session_scope() as session:
        window = await session.get(Window, WINDOW)
        assert window.origin_status == "unknown" and window.trusted_instance_key is None
        rows = await session.scalars(select(Message).where(Message.window_id == WINDOW, Message.role == "user"))
        return {row.text: row for row in rows}


async def test_identical_event_in_shared_group_has_two_independent_turns(
    logged_in, protocol_wire, monkeypatch,
):
    # 共享别名没有任一实例的原生浏览凭据。用普通文本模型隔离验证轮次和撤回归属。
    monkeypatch.setattr("ling.models.router.provider_native_tools_support", lambda _provider: False)
    chat = await _ready(logged_in, monkeypatch)
    await _publish_global_policy(logged_in, {
        "group_reply_delivery_enabled": True, "group_attention_deferred": False,
        "rest_may_skip": False,
    })
    bodies = {name: _message(name, mention=True) for name in ("alpha", "bravo")}
    result = {name: await _send(logged_in, name, body) for name, body in bodies.items()}
    turns = {name: data.get("turn_id") for name, data in result.items()}
    assert all(turns.values()) and turns["alpha"] != turns["bravo"], result
    assert all(data["delivered"] for data in result.values()), result
    users = await _users()
    assert len(users) == 3
    for name, body in bodies.items():
        # 入站正文保留了协议 @ 标记。
        assert [row.turn_id for text, row in users.items() if text.endswith(name)] == [turns[name]], users
        assert (await _send(logged_in, name, body)).get("duplicate") is True
    assert len(chat.requests) == 2
    assert not protocol_wire.sends()
    assert [call["host"] for call in protocol_wire.calls if call["path"] == "/send_group_msg"] == [
        "alpha.onebot.example.test", "bravo.onebot.example.test",
    ]
    assert (await _recall(logged_in, "alpha"))["reason"] == "retracted"
    users = await _users()
    assert {row.turn_id for row in users.values() if row.retracted_at} == {turns["alpha"]}


@pytest.mark.parametrize("shared", [False, True])
async def test_native_group_view_requires_a_matching_instance(
    logged_in, protocol_wire, monkeypatch, shared,
):
    chat = await _ready(logged_in, monkeypatch, shared=shared)
    await _publish_global_policy(logged_in, {
        "group_reply_delivery_enabled": True, "group_attention_deferred": False,
        "rest_may_skip": False,
    })
    results = [await _send(logged_in, name, _message(name, mention=True)) for name in ("alpha", "bravo")]
    if not shared:
        # Both authenticated routes have the same bot number. A mention of
        # that single number chooses just one handler, even with two receipts.
        assert results[0]["delivered"] and results[1]["decision"] == "record_only", results
        assert not results[1].get("turn_id") and len(chat.requests) == 1
        async with session_scope() as db:
            alternate = (await db.scalars(select(Window).filter_by(
                visibility="group_scope", origin_instance_id="bravo",
            ))).one()
            group = await current_group(db, alternate.id)
            assert group
            gid, target = group.id, alternate.id
        await _change(logged_in, gid, target)
        # A fresh mention after the handoff must use the new route's own
        # connector and native tools. It cannot replay the stored mirror.
        body = json.loads(_message("bravo", mention=True))
        body.update(time=int(time.time()) + 1, message_id=MID + 1)
        next_turn = await _send(logged_in, "bravo", json.dumps(body).encode())
        assert next_turn["delivered"] and next_turn.get("turn_id") != results[0].get("turn_id")
    sent = [call for call in protocol_wire.calls if call["path"] == "/send_group_msg"]
    assert not protocol_wire.sends()
    if shared:
        turns = [data.get("turn_id") for data in results]
        assert all(turns) and turns[0] != turns[1], results
        # 不允许从另一个命名空间借用同号消息、降级读取历史或在无来源时发出回复。
        assert all(data["handled_as"] == "failed" and not data["delivered"] for data in results)
        assert not chat.requests and not sent
    else:
        assert len(chat.requests) == 2
        for request in chat.requests:
            assert any(t["function"]["name"] == "qq_view" for t in request["tools"])
        assert [call["host"] for call in sent] == ["alpha.onebot.example.test", "bravo.onebot.example.test"]
        for call in sent:
            assert str(call["body"]["group_id"]) == str(GROUP)
            assert call["body"]["message"] == [{"type": "text", "data": {"text": "收到这条消息。"}}]


async def test_same_number_unseen_recall_only_retracts_the_reporting_instance(
    logged_in, protocol_wire, monkeypatch,
):
    await _ready(logged_in, monkeypatch)
    for name in ("alpha", "bravo"):
        await _send(logged_in, name, _message(name, mention=False))
    users = await _users()
    assert set(users) == {"旧记录", "alpha", "bravo"}
    assert users["alpha"].attention_state == users["bravo"].attention_state == "unseen"
    async with session_scope() as session:
        unauthenticated = await ConversationService(session).retract_message(
            window_ref=REFERENCE, platform_message_id=str(MID),
        )
        assert unauthenticated.status == "unmatched"
    result = await _recall(logged_in, "bravo")
    assert result["reason"] == "retracted" and result["after_seen"] is False
    users = await _users()
    assert users["bravo"].retracted_at is not None
    assert users["alpha"].retracted_at is None and users["旧记录"].retracted_at is None
    assert (await _recall(logged_in, "bravo")).get("duplicate") is True
    async with session_scope() as session:
        unread = await ConversationService(session).unseen_messages(WINDOW)
        assert users["alpha"].id in {row.message_id for row in unread}
        assert users["bravo"].id not in {row.message_id for row in unread}
    assert (await _recall(logged_in, "alpha"))["reason"] == "retracted"
    after = await _users()
    assert after["alpha"].retracted_at is not None and after["旧记录"].retracted_at is None
    assert after["bravo"].retracted_at == users["bravo"].retracted_at


async def test_foreign_instance_cannot_recall_even_a_unique_new_group_message(
    logged_in, protocol_wire, monkeypatch,
):
    await _ready(logged_in, monkeypatch)
    await _send(logged_in, "alpha", _message("alpha", mention=False))
    assert (await _recall(logged_in, "bravo"))["reason"] == "unmatched"
    assert (await _users())["alpha"].retracted_at is None
    assert (await _recall(logged_in, "alpha"))["reason"] == "retracted"
    assert (await _users())["alpha"].retracted_at is not None


async def test_late_original_does_not_enter_another_turn_or_hide_peer(
    logged_in, protocol_wire, monkeypatch,
):
    chat = await _ready(logged_in, monkeypatch)
    assert (await _recall(logged_in, "alpha"))["reason"] == "unmatched"
    await _send(logged_in, "alpha", _message("alpha", mention=True))
    assert set(await _users()) == {"旧记录"}
    assert not chat.requests
    await _send(logged_in, "bravo", _message("bravo", mention=False))
    assert set(await _users()) == {"旧记录", "bravo"}


async def test_shared_window_quoted_audio_checks_the_recorded_origin(logged_in):
    import hashlib

    from ling.domains.consent.service import ConsentService
    from ling.domains.conversation.service import (
        PLATFORM_MESSAGE_ORIGIN_SCOPE,
        platform_message_origin_key,
    )
    from ling.domains.media.service import MediaEvidenceService
    from ling.infra.models import utcnow
    from ling.kernel.voice_quotes import inspect_quoted_voice, make_quote_source

    actor = logged_in.settings.actor_id
    subject = logged_in.subject_id
    ref = f"shared:private:{USER_ID}"
    origins = {key: platform_message_origin_key(("onebot", key), ref, SELF_ID) for key in ("alpha", "bravo")}
    async with session_scope() as db:
        db.add(Window(
            id=WINDOW, actor_id=actor, persona_id="persona_ling", subject_id=subject, channel="onebot",
            title=ref, visibility="window_private", origin_status="unknown", origin_manually_bound=True,
        ))
        await db.flush()
        await ConsentService(db).grant(subject_id=subject, scope="media.inbound")
        db.add(Message(id="old", window_id=WINDOW, role="user", text="", sequence=1, retracted_at=utcnow()))
        db.add(IdempotencyKey(id="mid", scope=PLATFORM_MESSAGE_ID_SCOPE, key="old", result_ref=str(MID)))
        db.add(IdempotencyKey(id="origin", scope=PLATFORM_MESSAGE_ORIGIN_SCOPE, key="old", result_ref=origins["alpha"]))
        media = MediaEvidenceService(db, actor_id=actor)
        for name, origin in origins.items():
            event = "legacy_" + hashlib.sha256(f"{origin}{SELF_ID}:{MID}".encode()).hexdigest()
            await media.record(
                subject_id=subject, window_id=WINDOW, media_ref=f"{name}.wav",
                kind="audio", source_event_id=event,
            )
        await db.flush()
        for name, origin in origins.items():
            source = make_quote_source(f"{SELF_ID}:991", str(MID), "shared", recall_scopes=[])
            assert source is not None
            source["message_origin"] = origin
            voice = await inspect_quoted_voice(
                db, source, actor_id=actor, window_id=WINDOW, subject_id=subject, namespace="shared",
            )
            assert voice is not None
            if name == "alpha":
                assert not voice.items and "已被撤回" in voice.note
            else:
                assert [item["ref"] for item in voice.items] == ["bravo.wav"]
