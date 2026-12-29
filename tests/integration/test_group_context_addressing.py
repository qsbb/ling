"""Real QQ entry, production model request, synthetic accounts and receipts only."""

from __future__ import annotations

import json

import pytest
from sqlalchemy import select

from ling.infra.db import session_scope
from ling.infra.models import Message, Operation
from ling.kernel.qq_browse import QQBrowse
from tests.integration.test_group_participation_acceptance import GROUP, PASS, _reply
from tests.integration.test_group_participation_acceptance import room as room
from tests.integration.test_onebot_loop import _event_body, _post

pytestmark = pytest.mark.w0_web
SELF = "10001"
AUTHOR = "27400201"
TARGET = "27400202"
SPEAKER = "27400203"


def _extract(messages, kind):
    token = f'<external_data kind="{kind}" untrusted="true">'
    body = next(m["content"] for m in messages if token in m["content"])
    return json.loads(body.split(token, 1)[1].split("</external_data>", 1)[0])


async def _say(room, mid, user, parts, *, group=GROUP):
    response = await _post(room.env, _event_body(
        message_id=mid, message_type="group", sub_type="normal", group_id=int(group),
        user_id=int(user), sender={"nickname": "同名群友", "card": "同名群友", "user_id": int(user)},
        message=parts, raw_message=parts if isinstance(parts, str) else "",
    ))
    assert response.status_code == 200
    result = response.json()
    assert result["accepted"], result
    return result


async def test_separate_at_opens_native_choice_and_keeps_silence_available(room):
    await room.configure(debug=False)
    room.answer = PASS
    first = await _say(room, 80501, SPEAKER, "[CQ:at,qq=10001]")
    assert "补充" in first["reason"] and not room.payloads
    answer = await _say(room, 80502, SPEAKER, "车站附近有什么展览？")
    assert len(room.payloads) == 1 and not answer["delivered"] and not room.peer.attempts
    shown = _extract(room.payloads[0]["messages"], "qq_viewport")["messages"]
    assert [m["message_id"] for m in shown] == ["80501", "80502"]
    assert shown[0]["mentions"][0]["target"] == "self" and not shown[1]["mentions"]
    async with session_scope() as db:
        states = list(await db.scalars(select(Message.attention_state).where(Message.role == "user")))
        assert states == ["seen", "seen"]


async def test_native_group_request_keeps_explicit_targets_separate_from_the_quoted_author(room):
    await room.configure(debug=True)
    await _say(room, 80301, AUTHOR, "昨晚把备用钥匙放进木盒。")
    await _say(room, 80302, TARGET, "我来找盒子。")
    await _say(room, 80303, TARGET, "别的群才有这份文字。", group=str(int(GROUP) + 1))
    start = len(room.payloads)
    result = await _say(room, 80304, SPEAKER, [
        {"type": "reply", "data": {"id": "80301"}},
        {"type": "at", "data": {"qq": TARGET}},
        {"type": "at", "data": {"qq": SELF}},
        {"type": "at", "data": {"qq": "all"}},
        {"type": "text", "data": {"text": "这两个是同一个位置吗？"}},
    ])
    assert not result["delivered"] and len(room.payloads) == start + 1 and not room.peer.attempts
    sent = room.payloads[start]["messages"]
    current = _extract(sent, "qq_viewport")["messages"][-1]
    assert current["message_id"] == "80304" and current["sender_account"] == SPEAKER
    assert [item["target"] for item in current["mentions"]] == [TARGET, "self", "all"]
    assert current["quote"]["message_id"] == "80301" and current["quote"]["author"]["account"] == AUTHOR
    assert "别的群才有这份文字" not in json.dumps(sent, ensure_ascii=False)
    assert current["unread"] is True
    before = len(room.payloads)
    await _say(room, 80305, SPEAKER, [{"type": "text", "data": {"text": f"单纯提到 @ {TARGET}"}}])
    plain = _extract(room.payloads[before]["messages"], "qq_viewport")["messages"][-1]
    assert plain["mentions"] == [] and plain["quote_message_id"] is None


@pytest.mark.parametrize("delivered", [True, False])
async def test_next_group_request_shows_actual_own_speech_once_and_never_a_failed_draft(room, delivered):
    await room.configure(debug=True)
    own = "我刚才把纸星放到空盘里。"
    room.answer = _reply(own)
    room.peer.reject = None if delivered else 1
    first = await _say(room, 80401, AUTHOR, "刚刚收拾到哪儿了？")
    assert first["delivered"] is delivered
    room.answer = PASS
    before = len(room.payloads)
    current = await _say(room, 80402, SPEAKER, "原来是这样。")
    assert not current["delivered"] and len(room.payloads) == before + 1
    sent = room.payloads[before]["messages"]
    data = _extract(sent, "qq_viewport")
    visible_self = [row for row in data["messages"] if row["role"] == "assistant"]
    if delivered:
        [spoken] = visible_self
        assert spoken["message_id"] == "9001" and spoken["sender"] == "你"
        assert spoken["text"] == own and spoken["unread"] is False
    else:
        assert visible_self == []
    assert json.dumps(sent, ensure_ascii=False).count(own) == int(delivered)
    assert len(room.peer.attempts) == 1


async def test_text_only_group_request_has_the_same_current_address_edges(room, monkeypatch):
    await room.configure(debug=True)
    await _say(room, 80501, AUTHOR, "书签夹在蓝色那页。")
    monkeypatch.setattr(QQBrowse, "profile_encodes_tools", staticmethod(lambda *_: False))
    await _say(room, 80502, SPEAKER, [
        {"type": "reply", "data": {"id": "80501"}},
        {"type": "at", "data": {"qq": SELF}},
        {"type": "at", "data": {"qq": TARGET}},
        {"type": "text", "data": {"text": "我理解对了吗？"}},
    ])
    packets = [json.loads(prompt) for prompt in room.outside if 'kind=\\"group_address\\"' in prompt]
    [sent] = packets
    facts = _extract(sent, "group_address")
    assert facts["message_id"] == "80502"
    assert [item["target"] for item in facts["mentions"]] == ["self", TARGET]
    assert facts["quote"] == {
        "message_id": "80501", "author": {"speaker": "member", "display": "同名群友", "account": AUTHOR},
    }


async def test_same_words_from_two_speakers_and_a_recall_remain_distinct(room):
    await room.configure(debug=True)
    repeated = "我把那张纸星搁在蓝盘里。"
    withdrawn = "这句话已经撤回，不要把原文当当前会话。"
    room.answer = _reply(repeated)
    assert (await _say(room, 80601, AUTHOR, "东西放哪儿了？"))["delivered"]
    room.answer = PASS
    await _say(room, 80602, AUTHOR, withdrawn)
    recalled = await _post(room.env, _event_body(
        post_type="notice", notice_type="group_recall", group_id=int(GROUP),
        message_id=80602, operator_id=int(AUTHOR), user_id=int(AUTHOR),
    ))
    assert recalled.json()["recalled"], recalled.text
    await _say(room, 80603, TARGET, repeated)
    before = len(room.payloads)
    await _say(room, 80604, SPEAKER, [
        {"type": "reply", "data": {"id": "9001"}},
        {"type": "at", "data": {"qq": TARGET}},
        {"type": "text", "data": {"text": "刚才你也是这样说的吗？"}},
    ])
    sent = room.payloads[before]["messages"]
    screen = _extract(sent, "qq_viewport")["messages"]
    matches = {(row["role"], row["message_id"]) for row in screen if row["text"] == repeated}
    assert matches == {("assistant", "9001"), ("user", "80603")}
    assert json.dumps(sent, ensure_ascii=False).count(repeated) == 2
    assert next(row for row in screen if row["message_id"] == "80603")["reply_locator"] == "[msg_id:80603]"
    current = screen[-1]
    assert current["quote"]["author"]["speaker"] == "self"
    assert [item["target"] for item in current["mentions"]] == [TARGET]
    assert withdrawn not in json.dumps(sent, ensure_ascii=False)
    before = len(room.payloads)
    await _say(room, 80605, SPEAKER, [
        {"type": "reply", "data": {"id": "80602"}},
        {"type": "text", "data": {"text": "原来的引用还在吗？"}},
    ])
    after_recall = room.payloads[before]["messages"]
    row = _extract(after_recall, "qq_viewport")["messages"][-1]
    assert row["quote"] == {"message_id": "80602", "author": None}
    assert withdrawn not in json.dumps(after_recall, ensure_ascii=False)
    assert len(room.peer.attempts) == 1


async def test_missing_receipt_account_is_not_reintroduced_by_group_guidance(room):
    await room.configure(debug=True)
    spoken = "确有成功状态，但这轮缺少同一账号证据。"
    room.answer = _reply(spoken)
    assert (await _say(room, 80701, AUTHOR, "房间里有几盏灯？"))["delivered"]
    async with session_scope() as db:
        operation = await db.scalar(select(Operation).where(Operation.kind == "delivery"))
        assert operation and operation.payload["onebot_account"]
        operation.payload = {key: value for key, value in operation.payload.items() if key != "onebot_account"}
    room.answer = PASS
    before = len(room.payloads)
    await _say(room, 80702, SPEAKER, "换个话题，散步吧。")
    sent = room.payloads[before]["messages"]
    assert spoken not in json.dumps(sent, ensure_ascii=False)
    assert not any(row["role"] == "assistant" for row in _extract(sent, "qq_viewport")["messages"])
    assert len(room.peer.attempts) == 1
