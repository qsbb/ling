
import pytest
from sqlalchemy import select

from ling import worker
from ling.domains.relationship.continuity import reply_boundaries, respect_boundaries
from ling.domains.relationship.service import RelationshipService
from ling.infra.db import session_scope
from ling.infra.models import (
    Message,
    ProactiveOpportunity,
    RelationshipEvent,
    Window,
)
from ling.kernel.outbound_hygiene import FollowupGuard, run_outbound_hygiene
from ling.kernel.self_recall import RECALL_PROMPT
from ling.models.router import StreamOutcome
from ling.ports.model import ModelChunk
from tests.integration.test_independent_activity import _accepted_share, _base
from tests.integration.test_independent_onebot import _completed_prompt, _qq
from tests.integration.test_reply_failure_diagnosis import _is_choice_call


@pytest.mark.parametrize(
    "text,expected",
    [
        ("我看到你发的青桐街消息。", "received"),
        ("我没看到你发的青桐街消息。", None),
        ("青桐街，我没有说我同意。", None),
        ("关于青桐街，朋友说我同意。", None),
        ("青桐街，不是我同意，是别人同意。", None),
        ("青桐街我明白你的意思，但我不同意。", None),
        ("青桐街，我同意。", "agreed"),
        ("青桐街后来怎么样了？", None),
        ("他说“我同意”，你说的青桐街是这个吗？", None),
    ],
)
async def test_share_feedback(logged_in, monkeypatch, text, expected):
    _, oid = await _accepted_share(logged_in, monkeypatch)
    await worker.handle_proactive_dispatch({})
    await _completed_prompt(await _qq(logged_in, 686002, text))
    async with session_scope() as s:
        opp = await s.get(ProactiveOpportunity, oid)
        assert opp.state == "sent"
        seen = opp.acknowledgement
    prompt = str(
        (await _completed_prompt(await _qq(logged_in, 686003, "我们后来怎么聊青桐街的？")))[
            "messages"
        ]
    )
    keys = ("对方说已收到", "对方明确认可了本次分享", "是否阅读、理解或认可仍未知")
    signals = [k for k in keys if k in prompt]
    assert signals and seen == expected
    if expected is None:
        assert signals == [keys[-1]]


@pytest.mark.parametrize(
    "text,expected",
    [
        ("谢谢你听我说。", "warmth"),
        ("麻烦你了，谢谢！", "warmth"),
        ("上班好烦，谢谢你听我说。", "warmth"),
        ("你错了，我很失望。", "conflict"),
        ("朋友说，你错了。", None),
        ("前台对我说，你错了，我很失望。", None),
        ("对方说“谢谢你”。", None),
    ],
)
async def test_relationship(logged_in, monkeypatch, text, expected):
    await _base(logged_in, monkeypatch)
    sub = logged_in.subject_id
    await worker.drain_outbox(limit=10, only_topic="relationship.update")
    async with session_scope() as s:
        before = (await RelationshipService(s).state(sub)).trust
    result = await _qq(logged_in, 688111, text)
    await _completed_prompt(result)
    await worker.drain_outbox(limit=10, only_topic="relationship.update")
    async with session_scope() as s:
        after = (await RelationshipService(s).state(sub)).trust
        event = await s.scalar(
            select(RelationshipEvent).where(RelationshipEvent.turn_id == result["turn_id"])
        )
        if expected is None:
            assert event is None and after == before
            return
        assert event and event.kind == expected
        if expected == "warmth":
            assert after >= before


@pytest.mark.parametrize(
    "text,expected",
    [("别催我。", True), ("麻烦催我。", False), ("请催我。", False), ("慢慢来。", False)],
)
async def test_boundary(logged_in, monkeypatch, text, expected):
    _, wid = await _base(logged_in, monkeypatch)
    assert (await _qq(logged_in, 688211, text))["delivered"]
    async with session_scope() as s:
        rules = await reply_boundaries(
            s, window=await s.get(Window, wid), subject_id=logged_in.subject_id
        )
    assert ("催促" in rules) == expected


@pytest.mark.parametrize(
    "text,block",
    [
        ("快点交作业！", True),
        ("不用赶紧做完，明天再说。", False),
        ("我想快点见到你。", False),
        ("慢慢来。", False),
    ],
)
def test_pressure(text, block):
    result = respect_boundaries(text, ["催促"])
    assert (text != result) == block


def test_style():
    guard = FollowupGuard()
    first = "到家给我发个消息。祝你周末愉快！"
    second = "到了车站别慌。要是错过末班车，随时来找我，我去接你。"
    answers = [
        run_outbound_hygiene(x, channel="onebot", subject_id="same", guard=guard).text
        for x in (first, second)
    ]
    control = run_outbound_hygiene(second, channel="onebot", subject_id="other", guard=guard).text
    assert answers[1] == control == second


def model_outputs(monkeypatch, env, outputs):
    live = env.app.state.router
    original = live.stream
    order = []

    async def model(config, *, profile, messages, **kw):
        if profile in {"dialogue.fast", "life.action"}:
            if messages[0].content == RECALL_PROMPT:
                assert profile == "life.action"
                order.append("behavior")
                x = '{"action":"continue"}'
            elif _is_choice_call(messages):
                assert profile == "life.action"
                x = '{"respond":true,"reason":"想接话","length":"normal"}'
            else:
                assert profile == "dialogue.fast"
                order.append("language")
                x = outputs.pop(0)
            yield ModelChunk(delta=x), StreamOutcome()
            yield ModelChunk(done=True, finish_reason="stop"), StreamOutcome(text=x, finish_reason="stop")
        else:
            async for event in original(config, profile=profile, messages=messages, **kw):
                yield event

    monkeypatch.setattr(live, "stream", model)
    return order


@pytest.mark.parametrize(
    "text,block",
    [
        ("我想快点见到你。", False),
        ("快点交作业！", True),
        ("不用赶紧做完，明天再说。", False),
    ],
)
async def test_web_boundary(logged_in, monkeypatch, text, block):
    from tests.integration.test_w0_web import _new_session, _send

    client = logged_in.client
    wid = await _new_session(client)
    outputs = [text] * 2
    order = model_outputs(monkeypatch, logged_in, outputs)
    before = await _send(client, wid, "今天有什么想说的吗？")
    assert before[-1][1]["message"]["text"] == text
    r = await client.post("/v1/relationship/preferences/boundary", json={"text": "催促"})
    assert r.status_code == 200
    after = await _send(client, wid, "还有什么想说的吗？")
    answer = after[-1][1]["message"]["text"]
    saved = (await client.get(f"/v1/sessions/{wid}/messages")).json()["messages"][-1]["text"]
    assert order == ["language", "behavior", "language"]
    assert not outputs and saved == answer
    assert (answer != text) == block


async def test_qq_style(logged_in, monkeypatch):
    transport, wid = await _base(logged_in, monkeypatch)
    first = "今天玩得开心。祝你周末愉快！"
    second = "到了车站别慌。要是错过末班车，随时来找我，我去接你。"
    outputs = [first, second]
    order = model_outputs(monkeypatch, logged_in, outputs)
    for i, x in enumerate(["准备去坐车啦。", "万一没车怎么办？"]):
        previous = len(transport.sent)
        result = await _qq(logged_in, 688515 + i, x)
        assert result["delivered"]
        async with session_scope() as s:
            saved = await s.scalar(
                select(Message.text).where(
                    Message.turn_id == result["turn_id"], Message.role == "actor"
                )
            )
        calls = str(transport.sent[previous:])
        assert saved == [first, second][i]
        if i == 0:
            assert "祝你周末愉快" in calls
    assert order == ["language", "behavior", "language"]
    assert not outputs and "我去接你" in calls


def test_pressure_leaves_independent_content_alone():
    from ling.domains.relationship.preferences import boundary_from_message

    assert boundary_from_message("别再提醒我。") is None
    assert boundary_from_message("别再提考试了。") == "考试"
    assert respect_boundaries("快点好起来呀。", ["催促"]) == "快点好起来呀。"
    assert respect_boundaries("快点交作业！我把书带来了。", ["催促"]) == "我把书带来了。"
    assert respect_boundaries("我不会催促你。", ["催促"]) == "我不会催促你。"
    assert respect_boundaries("你还记得月考吗？今天有雨。", ["月考"]) == "今天有雨。"

@pytest.mark.parametrize("text,expected", [
    ("请别再提画展。", ["画展"]), ("别再提画展，除非我先问你。", []),
    ("别再提画展，刚才那句是台词。", []), ("别再提画展？我没说过这话。", []),
    ("别再提画展了吗？", []), ("别再提画展了。", ["画展"]),
])
async def test_only_unambiguous_boundaries_persist(logged_in, text, expected):
    from ling.domains.relationship.preferences import preferences
    from tests.integration.test_tools_turn_wiring import _web_turn

    await _web_turn(logged_in, text=text)
    async with session_scope() as db:
        rules = await preferences(db, actor_id=logged_in.settings.actor_id,
                                  subject_id=logged_in.subject_id, scope="private", active_only=True)
        assert [r.text for r in rules if r.kind == "boundary"] == expected
