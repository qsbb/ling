"""A file share is a social event, neither a request to open it nor a promise to speak."""

import pytest
from sqlalchemy import select

from ling.domains.conversation.service import ConversationService
from ling.infra.db import session_scope
from ling.infra.models import IdempotencyKey, Message
from ling.infra.security import SecretBox
from ling.settings.service import ConfigService
from tests.integration.test_onebot_loop import (
    GROUP,
    FakeOneBot,
    _bind,
    _ChoiceRouter,
    _event_body,
    _install,
    _post,
)

pytestmark = pytest.mark.w0_web


@pytest.mark.usefixtures("enabled_group_replies")
@pytest.mark.parametrize("speak", [False, True])
async def test_unaddressed_file_uses_same_group_chooser_in_both_directions(
    logged_in, monkeypatch, speak
):
    fake = FakeOneBot()
    connector = _install(logged_in, fake)
    await _bind(logged_in)

    async def no_fetch(**kwargs):
        pytest.fail("an unsolicited file share is not permission/intent to read its bytes")

    monkeypatch.setattr(connector, "fetch_quoted_file", no_fetch)
    async with session_scope() as session:
        svc = ConfigService(
            session,
            SecretBox(logged_in.settings),
            test_mode_default=logged_in.settings.test_mode,
            persona_id=logged_in.settings.persona_id,
        )
        draft = await svc.save_draft(dialogue={"group_attention_deferred": False})
        await svc.publish(draft.revision)
    chooser = _ChoiceRouter(logged_in.app.state.router, respond=speak, reason="看当下气氛")
    logged_in.app.state.router = chooser
    try:
        msg = _event_body(
            message_id=2221,
            message_type="group",
            group_id=int(GROUP),
            sub_type="normal",
            message=[
                {"type": "file", "data": {"file": "排练清单.md", "file_id": "id-for-rehearsal"}}
            ],
            raw_message="",
        )
        result = (await _post(logged_in, msg)).json()
    finally:
        logged_in.app.state.router = chooser._inner
    assert result["accepted"] and result["delivered"] is speak, result
    assert chooser.choice_calls and any(
        "排练清单.md" in (m.content or "") for m in chooser.choice_calls[-1]["messages"]
    )
    assert bool([s for s in fake.sent if s["action"] == "send_group_msg"]) is speak
    async with session_scope() as db:
        row = await db.scalar(select(Message).where(Message.role == "user"))
        assert (
            row
            and row.text == "[file]"
            and (await ConversationService(db).quoted_message(row.window_id, "2221")).message_id
            == row.id
        )
        assert (
            await db.scalar(
                select(IdempotencyKey.result_ref).where(
                    IdempotencyKey.key == row.id, IdempotencyKey.scope == "platform_msgid"
                )
            )
            == "2221"
        )


@pytest.mark.parametrize("speak", [True, False])
async def test_default_group_poll_sees_unopened_file_and_can_pass_or_reply(
    logged_in, monkeypatch, speak
):
    from ling.domains.attention.service import GroupAttentionScheduler
    from tests.integration.test_attention_polling import _Chooser

    fake = FakeOneBot()
    connector = _install(logged_in, fake)
    await _bind(logged_in)

    async def no_fetch(**kwargs):
        pytest.fail("an ordinary attention poll may examine metadata, not the file body")

    monkeypatch.setattr(connector, "fetch_quoted_file", no_fetch)
    response = (await _post(logged_in, _event_body(
        message_id=2232, message_type="group", group_id=int(GROUP), sub_type="normal",
        raw_message="", message=[{
            "type": "file", "data": {"file": "演出时间.md", "file_id": "opaque-not-a-prompt"},
        }],
    ))).json()
    assert response["accepted"] and not response["delivered"]
    chooser = _Chooser(respond=speak)
    async with session_scope() as session:
        message = await session.scalar(select(Message).where(Message.role == "user"))
        assert message and message.text == "[file]" and message.attention_state == "unseen"
        result = await GroupAttentionScheduler(session, actor_id="actor_ling").poll_window(
            message.window_id, chooser=chooser,
        )
        assert result.target_message_id == (message.id if speak else None)
    assert result.unseen_count == result.llm_calls == len(chooser.calls) == 1
    assert result.decision == ("replied" if speak else "ignored")
    assert "演出时间.md" in chooser.calls[0] and "opaque-not-a-prompt" not in chooser.calls[0]
    assert not [s for s in fake.sent if s["action"] == "send_group_msg"]
