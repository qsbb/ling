from __future__ import annotations

import pytest
from sqlalchemy import select

from ling.domains.identity.service import IdentityService
from ling.infra.db import session_scope
from ling.infra.models import ActorAccount, IdempotencyKey, Message, Window, utcnow
from ling.infra.platform_messages import ONEBOT_VIEW_SOURCE_SCOPE, PLATFORM_MESSAGE_ID_SCOPE
from tests.integration.test_onebot_loop import (
    CFG,
    GROUP,
    QQ_USER,
    FakeOneBot,
    _bind,
    _event_body,
    _install,
    _post,
)

pytestmark = pytest.mark.w0_web


def personal(qq: str) -> str:
    return f"https://q1.qlogo.cn/g?b=qq&nk={qq}&s=100"


async def test_onebot_avatars_use_platform_targets_and_each_message_author(logged_in):
    fake = FakeOneBot()
    _install(logged_in, fake)
    await _bind(logged_in)
    second, third = "20003", "20004"
    async with session_scope() as db:
        await IdentityService(db).bind_account(
            subject_id=logged_in.subject_id, connector_instance=CFG.instance_id,
            external_account_id=second, proof="proven",
        )
        await db.commit()

    async def receive(sender: str, mid: int, **updates) -> str:
        options = dict(
            message_type="group", group_id=int(GROUP), sub_type="normal",
            message_id=mid, user_id=int(sender), message=f"样本 {mid}",
            sender={"nickname": "同名", "card": "同名", "role": "member"},
        )
        options.update(updates)
        response = await _post(logged_in, _event_body(**options))
        assert response.status_code == 200, response.text
        return response.json()["message_id"]

    private = await _post(logged_in, _event_body(message_id=955000))
    assert private.status_code == 200, private.text
    private_turn = private.json()["turn_id"]
    assert private_turn is not None
    old = await receive(QQ_USER, 955001)
    new = await receive(second, 955002)
    different_person = await receive(third, 955003)
    anon_subtype = await receive(second, 955004, sub_type="anonymous")
    anon_object = await receive(third, 955005, anonymous={"id": 123, "flag": "synthetic"})
    async with session_scope() as db:
        private_row = await db.scalar(select(Message).where(Message.turn_id == private_turn, Message.role == "user"))
        assert private_row is not None
        private_message, private_window_id = private_row.id, private_row.window_id
        group_window_id = (await db.get(Message, old)).window_id
        assert (await db.get(Message, old)).sender_subject_id == (await db.get(Message, new)).sender_subject_id
        assert (await db.get(Message, new)).sender_subject_id != (await db.get(Message, different_person)).sender_subject_id

        # Losing the old author’s account binding cannot change what they originally sent as.
        previous = await db.scalar(select(ActorAccount).where(
            ActorAccount.connector_instance == CFG.instance_id, ActorAccount.external_account_id == QQ_USER,
        ))
        previous.revoked_at = utcnow()
        group = await db.get(Window, group_window_id)
        # Renames are not used to locate the original platform target.
        group.title = "现在改名了"
        old_legacy = Message(
            id="msg_legacy_no_sender", window_id=group.id, role="user", state="completed",
            sequence=100, text="旧版没有记录原账号", sender_subject_id=logged_in.subject_id,
        )
        old_anon = Message(
            id="msg_legacy_anonymous", window_id=group.id, role="user", state="completed",
            sequence=101, text="旧版的匿名占位", sender_subject_id=logged_in.subject_id,
        )
        db.add_all([old_legacy, old_anon])
        db.add_all([
            IdempotencyKey(id="idem_legacy_anonymous_native", key=old_anon.id,
                           scope=PLATFORM_MESSAGE_ID_SCOPE, result_ref="955006"),
            IdempotencyKey(id="idem_legacy_anonymous_source", key=old_anon.id,
                           scope=ONEBOT_VIEW_SOURCE_SCOPE, result_ref=f"{CFG.self_id}:955006::80000000"),
        ])
        other = Window(
            id="win_qqbot_openid", actor_id=logged_in.settings.actor_id,
            persona_id=logged_in.settings.persona_id, subject_id=logged_in.subject_id,
            title="QQ 官方，不是 QQ 号", channel="qqbot", connector_window_ref="qqbot-test:private:20003",
            platform_account_ref="12345",
        )
        title_only = Window(
            id="win_title_only", actor_id=logged_in.settings.actor_id,
            persona_id=logged_in.settings.persona_id, subject_id=logged_in.subject_id,
            title="onebot-test:group:333333", channel="onebot",
        )
        zero_peer = Window(
            id="win_zero_peer", actor_id=logged_in.settings.actor_id,
            persona_id=logged_in.settings.persona_id, subject_id=logged_in.subject_id,
            title="零号不是账号", channel="onebot", connector_window_ref="onebot-test:private:00000",
        )
        alternate = Window(
            id="win_other_self", actor_id=logged_in.settings.actor_id,
            persona_id=logged_in.settings.persona_id, subject_id=logged_in.subject_id,
            title="同一个群，另一个离线的本方账号", channel="onebot",
            connector_window_ref=f"other-bot:group:{GROUP}", platform_account_ref="10002",
        )
        db.add_all([other, title_only, zero_peer, alternate])
        await db.commit()

    client = logged_in.client
    patched = await client.patch(f"/v1/sessions/{group_window_id}", json={"title": "换个群名"})
    assert patched.status_code == 200, patched.text
    group_avatar = f"https://p.qlogo.cn/gh/{GROUP}/{GROUP}/0/"
    assert patched.json()["avatar_url"] == group_avatar and patched.json()["display_name"] == "换个群名"
    sessions = {item["session_id"]: item for item in (await client.get("/v1/sessions")).json()["sessions"]}
    assert sessions[group_window_id]["avatar_url"] == group_avatar
    assert sessions[private_window_id]["avatar_url"] == personal(QQ_USER)
    for key in (group_window_id, private_window_id):
        assert sessions[key]["actor_avatar_url"] == personal("10001")
        assert sessions[key]["actor_avatar_url"] != sessions[key]["avatar_url"]
    assert sessions["win_other_self"]["avatar_url"] == group_avatar
    assert sessions["win_other_self"]["actor_avatar_url"] == personal("10002")
    for key in ("win_qqbot_openid", "win_title_only", "win_zero_peer"):
        assert sessions[key]["actor_avatar_url"] is None
    assert sessions["win_qqbot_openid"]["avatar_url"] is None
    assert sessions["win_title_only"]["avatar_url"] is None
    assert sessions["win_zero_peer"]["avatar_url"] is None

    path = f"/v1/sessions/{group_window_id}/messages"
    messages = {m["message_id"]: m for m in (await client.get(path)).json()["messages"]}
    assert messages[old]["sender_avatar_url"] == personal(QQ_USER)
    assert messages[new]["sender_avatar_url"] == personal(second)
    assert messages[different_person]["sender_avatar_url"] == personal(third)
    assert messages[new]["sender_name"] == messages[different_person]["sender_name"] == "同名"
    assert messages[old]["sender_id"] == QQ_USER and messages[new]["sender_id"] == second
    assert messages["msg_legacy_no_sender"]["sender_avatar_url"] is None
    for lid in (anon_subtype, anon_object, old_anon.id):
        assert messages[lid]["sender_name"] == "匿名群友"
        assert messages[lid]["sender_id"] is None and messages[lid]["sender_avatar_url"] is None
    private_msgs = (await client.get(f"/v1/sessions/{private_window_id}/messages")).json()["messages"]
    private_sender = next(msg for msg in private_msgs if msg["message_id"] == private_message)
    assert private_sender["sender_id"] == QQ_USER and private_sender["sender_avatar_url"] == personal(QQ_USER)
    assert any(msg["role"] == "actor" for msg in private_msgs)
    assert all(msg["sender_avatar_url"] is None for msg in private_msgs if msg["role"] == "actor")
