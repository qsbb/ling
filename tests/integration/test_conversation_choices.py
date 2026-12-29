
import pytest
from sqlalchemy import select

from ling import worker
from ling.domains.relationship.continuity import reply_boundaries, respect_boundaries
from ling.domains.relationship.preferences import blocks_topic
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
    "text",
    ["谢谢你听我说。", "麻烦你了，谢谢！", "上班好烦，谢谢你听我说。", "你错了，我很失望。",
     "朋友说，你错了。", "前台对我说，你错了，我很失望。", "对方说“谢谢你”。"],
)
async def test_relationship(logged_in, monkeypatch, text):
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
        assert event is None and after == before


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
    saved = (await client.get(f"/v1/sessions/{wid}/messages")).json()["messages"][-1]["text"]
    assert order == ["language", "behavior", "language"]
    assert not outputs
    if block:
        assert after[-1][1]["message"] is None and after[-1][1]["decision"] == "boundary_blocked"
        assert saved == "还有什么想说的吗？"
    else:
        assert saved == after[-1][1]["message"]["text"] == text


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
    assert boundary_from_message("别再提考试这个话题了。") == "考试"
    assert boundary_from_message("别再提考试这件事了。") == "考试"
    assert boundary_from_message("别再提考试这件事了，除非我先提。") is None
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


@pytest.mark.parametrize("request_text,answer,scope", [
    ("别提这个了。", "这个天气真舒服。", None),
    ("别提有多开心了。", "我知道你有多开心。", None),
    ("别再提那件事了。", "那件事已经过去了。", None),
    ("别主动提考试了。", "你的考试在周五。", "opening"),
    ("不要再主动提起考试。", "你的考试在周五。", "opening"),
    ("别再提考试了。", "你的考试在周五。", "all"),
])
async def test_boundary_scope_in_other_window_and_proactive_contact(
    logged_in, monkeypatch, request_text, answer, scope,
):
    from tests.integration.test_w0_web import _new_session, _send

    client = logged_in.client
    first = await _new_session(client)
    other = await _new_session(client)
    outputs = ["嗯，我们换个话题吧。", answer]
    model_outputs(monkeypatch, logged_in, outputs)
    first_reply = await _send(client, first, request_text)
    assert first_reply[-1][1]["message"]["text"] == "嗯，我们换个话题吧。"
    prefs = (await client.get("/v1/relationship/preferences")).json()["preferences"]
    if scope:
        [item] = prefs
        assert item["text"] == "考试" and item["proactive_only"] is (scope == "opening")
    else:
        assert not prefs
    async with session_scope() as db:
        target = await db.get_one(Window, other)
        args = dict(window=target, subject_id=logged_in.subject_id)
        assert ("考试" in await reply_boundaries(db, **args)) == (scope == "all")
        assert ("考试" in await reply_boundaries(db, **args, proactive=True)) == bool(scope)
    events = await _send(client, other, "考试是哪天？" if scope else "说点别的吧。")
    assert not outputs
    history = (await client.get(f"/v1/sessions/{other}/messages")).json()
    if scope == "all":
        assert events[-1][1]["decision"] == "boundary_blocked"
        assert not any(name == "delta" and data.get("text") for name, data in events)
        assert answer not in str(history)
    else:
        assert events[-1][1]["message"]["text"] == answer and answer in str(history)


async def test_previous_automatic_boundaries_follow_their_sources(logged_in, monkeypatch):
    from ling.domains.relationship.preferences import save_preference
    from ling.infra.models import Message
    from tests.integration.test_w0_web import _new_session, _send

    client = logged_in.client
    window = await _new_session(client)
    model_outputs(monkeypatch, logged_in, ["嗯。", "知道了。"])
    for request_text, topic in (("别提这个了", "这个"), ("别主动提考试", "考试")):
        await _send(client, window, request_text)
        async with session_scope() as db:
            source = await db.scalar(select(Message).where(Message.text == request_text))
            await save_preference(
                db, actor_id=logged_in.settings.actor_id, subject_id=logged_in.subject_id,
                scope="private", kind="boundary", text=topic, state="active", source_message_id=source.id,
            )
    settings = (await client.get("/v1/relationship/preferences")).json()["preferences"]
    for item in settings:
        if item["text"] == "这个":
            assert item["state"] == "pending"
        else:
            assert item["text"] == "考试" and item["proactive_only"]
    async with session_scope() as db:
        assert not await reply_boundaries(
            db, window=await db.get_one(Window, window), subject_id=logged_in.subject_id,
        )
    assert (await client.post("/v1/relationship/preferences/boundary", json={"text": "这个"})).is_success
    async with session_scope() as db:
        assert await reply_boundaries(
            db, window=await db.get_one(Window, window), subject_id=logged_in.subject_id,
        ) == ["这个"]


async def test_new_explicit_topic_scope_replaces_old_scope_in_both_directions(logged_in, monkeypatch):
    from tests.integration.test_w0_web import _new_session, _send

    client = logged_in.client
    author, reader = await _new_session(client), await _new_session(client)
    model_outputs(monkeypatch, logged_in, [
        "好，先聊点别的。", "知道了。", "考试在周五。", "好。", "考试在周五。",
    ])
    path = "/v1/relationship/preferences"
    await _send(client, author, "别再提考试了。")
    [original] = (await client.get(path)).json()["preferences"]
    await _send(client, author, "以后别主动提考试。")
    [scoped] = (await client.get(path)).json()["preferences"]
    assert scoped["id"] == original["id"] and scoped["proactive_only"]
    answer = await _send(client, reader, "我的考试是哪天？")
    assert answer[-1][1]["message"]["text"] == "考试在周五。"

    await _send(client, author, "别再提考试了。")
    [absolute] = (await client.get(path)).json()["preferences"]
    assert absolute["id"] == original["id"] and not absolute["proactive_only"]
    blocked = await _send(client, reader, "我的考试是哪天？")
    assert blocked[-1][1]["decision"] == "boundary_blocked"


async def test_renamed_topic_keeps_its_scope_and_is_independent_of_the_old_name(logged_in):
    client = logged_in.client
    path = "/v1/relationship/preferences"
    created = await client.post(path + "/boundary", json={"text": "考试", "proactive_only": True})
    assert created.is_success and created.json()["proactive_only"]
    row = created.json()["id"]
    edited = await client.patch(f"{path}/{row}", json={"text": "新学校", "state": "active"})
    assert edited.is_success and edited.json()["proactive_only"]
    assert (await client.post(path + "/boundary", json={"text": "考试"})).is_success
    saved = (await client.get(path)).json()["preferences"]
    assert {x["text"]: x["proactive_only"] for x in saved} == {"考试": False, "新学校": True}
    collision = await client.patch(f"{path}/{row}", json={"text": "考试", "state": "active"})
    assert collision.status_code == 409
    assert (await client.get(path)).json()["preferences"] == saved
    edited = await client.patch(f"{path}/{row}", json={"state": "active", "proactive_only": False})
    assert edited.is_success and not edited.json()["proactive_only"]
    assert (await client.patch(f"{path}/{row}", json={"state": "disabled"})).is_success
    assert (await client.patch(f"{path}/{row}", json={"state": "active"})).is_success
    assert all(not item["proactive_only"] for item in (await client.get(path)).json()["preferences"])


async def test_all_active_boundaries_reach_the_dialogue_context(logged_in):
    from ling.kernel.context import ContextCompiler
    from tests.integration.test_w0_web import _new_session

    client = logged_in.client
    window = await _new_session(client)
    topics = ["考试", "足球", "围棋", "钢琴", "花卉", "相册"]
    for topic in topics:
        assert (await client.post("/v1/relationship/preferences/boundary", json={"text": topic})).is_success
    async with session_scope() as db:
        compiled = await ContextCompiler(db).compile(
            subject_id=logged_in.subject_id, window_id=window, user_text="周六有什么安排？",
        )
        rules = "".join(m.content for m in compiled.messages if m.role == "system")
        assert all(topic in rules for topic in topics), rules


@pytest.mark.parametrize("draft,expected", [
    (">0.75 才能通过", ">0.75 才能通过"),
    (">_< 你怎么又逗我", ">_< 你怎么又逗我"),
    ("算式是 \x602**3**2\x60。", "算式是 2**3**2。"),
    ("你选~~左边~~右边。", "你选~~左边~~右边。"),
    ("> 这就是**重点**。", "这就是重点。"),
])
async def test_im_preserves_meaning_through_storage_and_delivery(logged_in, monkeypatch, draft, expected):
    transport, _ = await _base(logged_in, monkeypatch)
    model_outputs(monkeypatch, logged_in, [draft])
    previous = len(transport.sent)
    result = await _qq(logged_in, 693218, "你怎么想？")
    assert result["delivered"]
    async with session_scope() as db:
        saved = await db.scalar(
            select(Message.text).where(Message.turn_id == result["turn_id"], Message.role == "actor")
        )
    assert saved == expected
    assert expected in str(transport.sent[previous:])


@pytest.mark.parametrize("label,words,blocked", [
    ("考试", "我再思考。试试蓝釉吧。", False),
    ("考试", "我再思考，试试蓝釉吧。", False),
    ("考试", "我再思考. 试试蓝釉吧。", False),
    ("考试", "我再思考\n试试蓝釉吧。", False),
    ("考试", "我在思考：试试蓝釉吧。", False),
    ("考试", "这次考试在周五。", True),
    ("考试", "考 试在周五。", True),
    ("AI", "我给你发了 email。", False),
    ("AI", "He said hello.", False),
    ("AI", "写了一首关于ＡＩ的歌。", True),
    ("AI", "I like AI art.", True),
    ("AI", "读的是 A.I. 的入门书。", True),
    ("AI", "我在做AI绘画。", True),
    ("AI", "I'd rather wait.", False),
    ("夏令营", "一起去夏令营吗？", True),
    ("红楼梦", "想看《红·楼·梦》。", True),
    ("再见，少年", "刚看完《再见，少年》。", True),
])
def test_topic_matching_respects_clauses_and_words(label, words, blocked):
    assert blocks_topic(words, [label]) is blocked
    if not blocked:
        assert respect_boundaries(words, [label]) == words


async def test_overlapping_letters_never_erase_an_unrelated_reply(logged_in, monkeypatch):
    from tests.integration.test_w0_web import _new_session, _send

    client = logged_in.client
    window = await _new_session(client)
    for topic in ("AI", "考试"):
        created = await client.post("/v1/relationship/preferences/boundary", json={"text": topic})
        assert created.is_success and not created.json()["proactive_only"]
    unrelated = "我再思考。试试蓝釉吧。也可以用 email 寄给我。"
    kept = "试试蓝釉吧。"
    answer = "考试在周六。" + kept + "还有一门 ＡＩ 选修课。"
    model_outputs(monkeypatch, logged_in, [unrelated, answer])
    first = await _send(client, window, "这幅画你觉得怎么样？")
    assert first[-1][1]["message"]["text"] == unrelated
    second = await _send(client, window, "说说下一步吧。")
    assert second[-1][1]["message"]["text"] == kept
    history = (await client.get(f"/v1/sessions/{window}/messages")).json()
    assert unrelated in str(history) and answer not in str(history)
