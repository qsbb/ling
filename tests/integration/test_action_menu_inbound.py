"""Stream one character at a time through the production Web and OneBot entry points."""

import re
from datetime import UTC, datetime

import pytest
from sqlalchemy import select

from ling.capabilities.action_menu import Action, Selection, recent_people, targets_still_visible
from ling.infra.db import session_scope
from ling.infra.models import ActorAccount, MemoryRow, Message, OutboxEvent
from ling.models.router import StreamOutcome
from ling.ports.model import ModelChunk
from tests.integration.test_deferred_reply_intent import (
    _actor_texts,
    _deferred_rows,
    _make_turn,
    _new_window,
)
from tests.integration.test_onebot_loop import FakeOneBot, _bind, _event_body, _install, _post
from tests.integration.test_w0_web import _send
from tests.integration.test_watch_body_not_empty import _both_outs

pytestmark = pytest.mark.w0_web


def _script(env, monkeypatch, template, *, finish="stop", retry=None):
    inner = env.app.state.router
    output = []

    class Router:
        async def stream(self, config, *, profile, messages, **options):
            if messages and "只输出一个 JSON 对象" in (messages[0].content or ""):
                async for item in inner.stream(
                    config, profile=profile, messages=messages, **options
                ):
                    yield item
                return
            (menu,) = [
                m.content
                for m in messages
                if m.role == "system" and ("附加动作只在第一行写" in m.content or "群聊输出。" in m.content)
            ]
            text = retry if output and retry is not None else template
            if "{code}" in text:
                match = re.search(r"<<动作 ([A-HJ-NP-Z2-9]{4}) ", menu)
                assert match
                text = text.format(code=match[1])
            output.append((text, menu))
            for char in text:
                yield ModelChunk(delta=char), StreamOutcome()
            yield ModelChunk(done=True, finish_reason=finish), StreamOutcome(text=text)

    monkeypatch.setattr(env.app.state, "router", Router())
    return output


@pytest.mark.parametrize(
    ("template", "finish", "expected"),
    [
        ("<<动作 {code} 延后 90>>", "stop", "defer"),
        ("<<动作 {code} 延后 90>>", "length", "reject"),
        ("<<动作 0000 延后 90>>", "stop", "reject"),
        ("<<动作 {code} 延后 90", "stop", "reject"),
        ("<<动作 {code} 原文>>\n示例<<动作 {code} 延后 90>>", "stop", "literal"),
        ("[at:100200300]示范<<戳 u100200300>>文字", "stop", "text"),
        ("正文\n<<动作 {code} 延后 90>>", "stop", "text"),
        ("今天天气真好", "stop", "text"),
    ],
)
async def test_web_delivery_matches_persisted_reply(
    logged_in, monkeypatch, template, finish, expected
):
    sid = await _new_window(logged_in.client)
    output = _script(logged_in, monkeypatch, template, finish=finish)
    events = await _send(logged_in.client, sid, "在吗")
    ((generated, menu),) = output
    assert "延后 N" in menu and "提及 u1" not in menu
    texts = await _actor_texts(sid)
    pending = await _deferred_rows(sid)
    stream, final = _both_outs(events)
    assert len(pending) == int(expected == "defer")
    if expected in {"defer", "reject"}:
        assert not stream and not final and not texts
        assert ("turn.failed" if expected == "reject" else "turn.deferred") in dict(events)
    elif expected == "literal":
        assert not stream and texts == [final] == [generated.split("\n", 1)[1]]
    else:
        assert stream == final == generated and texts == [generated]


@pytest.mark.parametrize(("draft", "retry", "result"), [
    ("<<引用 m1>>\n旧草稿", "<<动作 {code} 引用 m1>>\n收到。", "quote"),
    ("\n  <<贴表情 m1 👍>>\r\n旧草稿", "收到。", "plain"),
    ("<<动作 {code} 戳 u1>>\n<<引用 m1>>\n旧草稿", "<<贴表情 m1 👍>>\n再错一次", "failed"),
])
async def test_private_short_actions_never_reach_onebot(logged_in, monkeypatch, draft, retry, result):
    peer = FakeOneBot()
    _install(logged_in, peer)
    await _bind(logged_in)
    output = _script(logged_in, monkeypatch, draft, retry=retry)
    response = await _post(logged_in, _event_body(message_id=777))
    assert response.status_code == 200
    (_, first), (_, second) = output
    assert all("贴表情" not in menu and "戳 u1" in menu and "引用 m1" in menu for menu in (first, second))
    assert "请重新选择" in second
    assert re.search(r"<<动作 (\w+) ", first)[1] != re.search(r"<<动作 (\w+) ", second)[1]
    logs = await logged_in.client.get("/v1/logs/inbound")
    (entry,) = logs.json()["items"]
    assert sum(p["reason"] == "private_action_retry" for p in entry["history"]) == 1
    assert "旧草稿" not in logs.text and "再错一次" not in logs.text
    async with session_scope() as session:
        stored = list(await session.scalars(select(Message.text).where(Message.role == "actor")))
    if result == "failed":
        assert not peer.sent and not stored and response.json()["handled_as"] == "failed"
        assert entry["current"]["status"] == "generation_failed"
        assert entry["current"]["reason"] == "private_action_format"
    else:
        (sent,) = peer.sent
        assert sent["action"] == "send_private_msg"
        segments = sent["body"]["message"]
        assert [s["data"]["id"] for s in segments if s["type"] == "reply"] == (["777"] if result == "quote" else [])
        assert "".join(s["data"]["text"] for s in segments if s["type"] == "text").strip() == "收到。"
        assert stored == ["收到。"] and entry["current"]["status"] == "delivered"


@pytest.mark.parametrize(("template", "expected"), [
    ("<<引用 m1>> 是示例", "<<引用 m1>> 是示例"),
    ("<<动作 {code} 原文>>\n<<贴表情 m1 👍>>", "<<贴表情 m1 👍>>"),
])
async def test_private_examples_are_text_only(logged_in, monkeypatch, template, expected):
    peer = FakeOneBot()
    _install(logged_in, peer)
    await _bind(logged_in)
    output = _script(logged_in, monkeypatch, template)
    response = await _post(logged_in, _event_body(message_id=777))
    assert response.json()["delivered"] and len(output) == 1
    (sent,) = peer.sent
    assert sent["action"] == "send_private_msg"
    assert sent["body"]["message"] == [{"type": "text", "data": {"text": expected}}]


@pytest.mark.parametrize("user_text, pet", [("请记住这个词：蓝鲸。", None), ("我养了一只蓝猫。", "蓝猫")])
async def test_invented_memory_marker_cannot_supply_a_fact_about_the_speaker(
    logged_in, monkeypatch, user_text, pet,
):
    from ling.worker import handle_memory_extract

    sid = await _new_window(logged_in.client)
    output = _script(logged_in, monkeypatch, '<<记住 slot=has_pet value="蓝鲸">>\n好。')
    events = await _send(logged_in.client, sid, user_text)
    assert output and events[-1][0] == "turn.completed"
    async with session_scope() as db:
        payload = (await db.scalars(select(OutboxEvent.payload).where(OutboxEvent.topic == "memory.extract"))).one()
    await handle_memory_extract(payload)
    async with session_scope() as db:
        pets = (await db.scalars(select(MemoryRow.text).where(MemoryRow.slot == "has_pet"))).all()
    if pet:
        assert len(pets) == 1 and pet in pets[0] and "蓝鲸" not in pets[0]
    else:
        assert not pets


@pytest.mark.parametrize(
    ("template", "expected"),
    [
        ("<<<QUOTE>>>777<<<QUOTE/>>><<<MENTION>>>U777<<<MENTION/>>><<<REPLY>>>回复<<<REPLY/>>>", "both"),
        ("<<<MENTION>>>U778<<<MENTION/>>><<<REPLY>>>回复<<<REPLY/>>>", "reject"),
        ("<<<MENTION u1 0000/>>><<<REPLY>>>回复<<<REPLY/>>>", "reject"),
        ("<<<MENTION>>>U777<<<MENTION/>>><<<REPLY>>>[msg_id:1]<<<REPLY/>>>", "reject"),
        ("<<<LITERAL>>>字面<<戳 u100200300>>示例<<<LITERAL/>>>", "literal"),
        ("<<旁听 | 打算 话题 等小林冒头>>", "reject"),
        ("<<引用 m1>>\n关不了呀。\n我又不是开关。", "reject"),
        ("<<<REPLY>>>不能先发<<<SPLIT/>>>中途截断", "reject"),
        ("<<<REPLY>>>好的<<<REPLY/>>>\n<<<TOPIC_NOTE>>>内部<<<TOPIC_NOTE/>>>", "reject"),
        ("[at:100200305]旧例", "text"),
    ],
)
async def test_group_actual_segments_and_history(
    logged_in,
    enabled_group_replies,
    monkeypatch,
    template,
    expected,
):
    fake = FakeOneBot()
    _install(logged_in, fake)
    await _bind(logged_in)
    output = _script(logged_in, monkeypatch, template)
    msg = "[CQ:at,qq=10001] 在吗"
    response = await _post(
        logged_in,
        _event_body(
            message_type="group",
            group_id=881011,
            user_id=100200300,
            message=msg,
            raw_message=msg,
            sender={"nickname": "演示", "sex": "unknown", "age": 0},
        ),
    )
    ((generated, menu),) = output
    assert "<<<MENTION>>>U777<<<MENTION/>>>" in menu and "U778" not in menu
    assert "<<<QUOTE>>>777<<<QUOTE/>>>" in menu and "短码" not in menu
    segments = [
        seg
        for call in fake.sent
        if call["action"] == "send_group_msg"
        for seg in call["body"]["message"]
    ]
    mentions = [seg["data"]["qq"] for seg in segments if seg["type"] == "at"]
    quotes = [seg["data"]["id"] for seg in segments if seg["type"] == "reply"]
    text = "".join(seg["data"]["text"] for seg in segments if seg["type"] == "text").strip()
    async with session_scope() as session:
        stored = list(
            await session.scalars(
                select(Message.text).where(
                    Message.turn_id == response.json()["turn_id"],
                    Message.role == "actor",
                )
            )
        )
    assert mentions == (["100200300"] if expected == "both" else [])
    assert quotes == (["777"] if expected == "both" else [])
    if expected == "reject":
        assert not segments and not stored
    else:
        public = {"both": "回复", "literal": "字面<<戳 u100200300>>示例"}.get(expected, generated)
        assert stored == [text] == [public]


async def test_only_an_unambiguous_live_binding_from_the_same_connector_can_be_mentioned(logged_in):
    rows = [
        ("ok", "a", "admin"),
        ("pending", "a", "pending"),
        ("other", "b", "proven"),
        ("two", "a", "proven"),
        ("two", "a", "admin"),
        ("revoked", "a", "proven"),
        ("current", "a", "proven"),
        ("absent", "a", "proven"),
    ]
    async with session_scope() as session:
        for i, (subject, instance, proof) in enumerate(rows):
            session.add(
                ActorAccount(
                    id=f"example{i}",
                    subject_id=subject,
                    external_account_id=str(100200300 + i),
                    connector_instance=instance,
                    proof=proof,
                    revoked_at=datetime.now(UTC) if subject == "revoked" else None,
                )
            )
        await session.flush()
        targets = await recent_people(
            session,
            source="a:100200306",
            current_subject="current",
            senders={str(i): row[0] for i, row in enumerate(rows[:-1])},
        )
        assert targets == [("100200300", "[msg_id:0] 的发送者")]


async def test_historical_target_rechecked_after_menu_issue(logged_in):
    window = await _new_window(logged_in.client)
    turn = await _make_turn(window, "之前说的话")
    async with session_scope() as session:
        message = (await session.scalars(select(Message).where(Message.turn_id == turn))).one()
        message.sender_subject_id = "sender"
        binding = ActorAccount(
            id="historical",
            subject_id="sender",
            external_account_id="100200300",
            connector_instance="a",
            proof="proven",
        )
        session.add(binding)
        await session.flush()
        origins = {}
        await recent_people(
            session,
            source="a:100200301",
            current_subject="current",
            senders={"22": "sender"},
            origins=origins,
        )
        assert origins == {"100200300": "22"}

        async def live(action, where=window):
            await session.flush()
            return await targets_still_visible(
                session,
                selection=Selection(actions=(action,)),
                window_id=where,
                sources={"22": message.id},
                senders={"22": "sender"},
                source="a:100200301",
                subject="current",
                origins=origins,
            )

        mention = Action("提及", "100200300")
        quote = Action("引用", "22")
        assert await live(mention) and await live(quote)
        assert not await live(quote, "other")
        binding.revoked_at = datetime.now(UTC)
        assert not await live(mention) and await live(quote)
        message.retracted_at = datetime.now(UTC)
        assert not await live(quote)
