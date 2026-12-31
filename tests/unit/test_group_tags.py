"""A group reply is public only after its complete envelope has been checked."""

import re

import pytest

from ling.capabilities.action_menu import Action, ActionMenu, Candidate, prepare_request
from ling.capabilities.chunking import plan_parts
from ling.capabilities.tag_specs import TurnEnvironment
from ling.ports.model import ChatMessageIn


def offered(*, preselected=False, can_note=True, silence=True):
    menu = ActionMenu.build(
        TurnEnvironment(channel="onebot", is_group=True, visible_message_ids={"82": "82", "83": "83"}),
        sender="100200300",
        people=[("100200301", "另一位")],
        member_marks={"100200300": "83", "100200301": "82"},
        can_react=True,
        voice=True,
        delay=False,
        group=True,
        silence=silence,
        can_note=can_note,
        preselected=preselected,
    )
    assert menu.issue([])
    return menu


def test_menu_teaches_complete_executable_examples_for_actions_that_need_reply():
    menu = offered()
    assert "发言以 <<<REPLY/>>> 结束" in menu.prompt
    assert all(re.fullmatch(r"[A-Z_]+/?", head) for head in re.findall(r"<<<([^<>]+)>>>", menu.prompt))
    for name, expected in [
        ("QUOTE", [Action("引用", "82"), Action("引用", "83")]),
        ("MENTION", [Action("提及", "100200300"), Action("提及", "100200301")]),
        ("VOICE", [Action("语音")]),
    ]:
        examples = [line for line in menu.prompt.splitlines() if f"<<<{name}" in line]
        assert len(examples) == len(expected)
        for example, target in zip(examples, expected, strict=True):
            start = example.index("<<<")
            end = example.index("<<<REPLY/>>>") + len("<<<REPLY/>>>")
            selection = menu.parse(example[start:end])
            assert selection.body and selection.actions == (target,)
    reactions = re.findall(r"<<<REACT>>>.+?<<<REACT/>>>", menu.prompt)
    assert [menu.parse(raw).first("贴表情").target for raw in reactions] == ["82", "83"]
    required = offered(silence=False, can_note=False)
    assert "<<<REPLY>>>" in required.prompt
    assert all(tag not in required.prompt for tag in ("<<<LISTEN", "<<<LEAVE", "<<<TOPIC_NOTE"))


def test_complete_reply_only_with_real_quote_and_multiple_bubbles():
    menu = offered()
    quote = "<<<QUOTE>>>83<<<QUOTE/>>>"
    assert quote in menu.prompt and "<<<SPLIT/>>>" in menu.prompt and "<<动作 " not in menu.prompt
    raw = f"{quote}<<<MENTION>>>U82<<<MENTION/>>>\n<<<REPLY>>>关不了呀。<<<SPLIT/>>>我又不是开关。<<<REPLY/>>>"
    for cut in range(len(raw) + 1):
        probe = Candidate(menu)
        assert not probe.feed(raw[:cut]) and not probe.feed(raw[cut:])
        result = probe.finish()
        assert not result.rejected and result.actions == (
            Action("引用", "83"),
            Action("提及", "100200301"),
        )
        assert result.body == "关不了呀。\n我又不是开关。"
        assert plan_parts(result.body, is_group=True) == ["关不了呀。", "我又不是开关。"]
        assert plan_parts(result.body, is_group=True, max_group_parts=1) == [result.body]


def test_reordering_group_messages_cannot_retarget_a_reply_or_poke():
    for order in ({"-708": "-708", "923": "923"}, {"923": "923", "-708": "-708"}):
        menu = ActionMenu.build(
            TurnEnvironment(channel="onebot", is_group=True, visible_message_ids=order),
            sender="100200300", people=[("100200301", "同名群友")],
            member_marks={"100200300": "923", "100200301": "-708"},
            group=True, silence=True, can_react=True, voice=False, delay=False,
        )
        prompt = menu.issue([])
        assert "<<<QUOTE>>>-708<<<QUOTE/>>>" in prompt and "<<<QUOTE>>>923<<<QUOTE/>>>" in prompt
        assert "短码" not in prompt and "100200300" not in prompt and "m1" not in prompt
        raw = ("<<<QUOTE>>>　-708 <<<QUOTE/>>>\n<<<MENTION>>>U-708<<<MENTION/>>>"
               "<<<POKE>>>U923<<<POKE/>>><<<REACT>>> 923 : ❤️ <<<REACT/>>>"
               "<<<REPLY>>>四  个字<<<REPLY/>>>")
        result = menu.parse(raw)
        assert result.body == "四  个字"
        assert result.actions == (
            Action("引用", "-708"), Action("提及", "100200301"), Action("戳", "100200300"),
            Action("贴表情", "923", "❤️"),
        )
        assert menu.parse("<<<POKE>>>U-708<<<POKE/>>>").rejected


def test_group_member_alias_requires_unambiguous_evidence():
    for mapping in ({}, {"100200300": "42", "100200301": "42"}, {"100200300": "not-visible"}):
        menu = ActionMenu.build(
            TurnEnvironment(channel="onebot", is_group=True, visible_message_ids={"42": "42"}),
            sender="100200300", people=[("100200301", "同名群友")], member_marks=mapping,
            group=True, silence=False, can_react=False, voice=False, delay=False,
        )
        prompt = menu.issue([])
        assert "MENTION" not in prompt and "POKE" not in prompt and "QUOTE" in prompt
        assert menu.parse("<<<POKE>>>U42<<<POKE/>>>").rejected


def test_group_delay_is_an_explicit_capability_and_exclusive():
    from ling.domains.deferred.state import MAX_DELAY_SECONDS

    menu = ActionMenu.build(
        TurnEnvironment(channel="onebot", is_group=True),
        sender=None, group=True, silence=True, can_react=False, voice=False, delay=True,
    )
    prompt = menu.issue([])
    template = "<<<DELAY>>>N<<<DELAY/>>>"
    assert template in prompt and f"1 到 {MAX_DELAY_SECONDS}" in prompt
    assert "<<<DELAY>>>90" not in prompt and menu.parse(template).rejected
    for seconds in ("1", "90", str(MAX_DELAY_SECONDS)):
        tag = f"<<<DELAY>>>{seconds}<<<DELAY/>>>"
        assert menu.parse(tag).actions == (Action("延后", seconds),)
        assert menu.parse(tag + "<<<REPLY>>>在<<<REPLY/>>>").rejected
        assert offered().parse(tag).rejected
    for seconds in ("0", "-1", "1.5", str(MAX_DELAY_SECONDS + 1), "1 2"):
        assert menu.parse(f"<<<DELAY>>>{seconds}<<<DELAY/>>>").rejected


@pytest.mark.parametrize(
    "template",
    [
        "<<<静默>>>私下原因<<<静默/>>>",
        "<<<silence/>>>",
        "<<<Reply>>>一<<<Reply/>>>",
        "<<<SILENCE>>>私下原因",
        "<<<SILENCE/>>>不能附带正文",
        "<<<SILENCE>>>看一下<<<WAIT/>>>",
        "<<<SILENCE>>>未完<<<SPLIT/>>>私下原因<<<SILENCE/>>>",
        "<<<SILENCE/>>><<<REPLY>>>在<<<REPLY/>>>",
        "沉默",
        "旁听",
        "关不了呀。",
        "<<引用 m1>>\n关不了呀。",
        "<<旁听 | 打算 话题 等小林冒头>>",
        "<<<REPLY>>>只写了一半",
        "<<<REPLY>>>结束标记缺斜杠<<<REPLY>>>",
        "<<<MENTION>>>U83<<<MENTION>>><<<REPLY>>>想法不错<<<REPLY/>>>",
        "<<<REPLY>>>想法不错<<<REPLY/>>><<<TOPIC_NOTE>>>稍后再想想<<<TOPIC_NOTE/>>>",
        "<<<REPLY>>>结尾错<<<NOTE/>>>",
        "<<<REPLY>>>一<<<REPLY/>>>二",
        "<<<REPLY>>>一<<<REPLY/>>><<<REPLY>>>二<<<REPLY/>>>",
        "<<<REPLY>>>一<<<REPLY/>>><<<",
        "<<<REPLY>>>一<<<SPLIT/>>><<<REPLY/>>>",
        "<<<REPLY>>><<<SPLIT/>>>二<<<REPLY/>>>",
        "<<<REPLY>>>一<<<SPLIT/>>><<<SPLIT/>>>二<<<REPLY/>>>",
        "<<<SPLIT/>>>",
        "<<<REPLY>>>正文\n<<旁听 | 打算 话题 等他们说完>><<<REPLY/>>>",
        "<<<REPLY>>>正文\n＜＜引用 m1＞＞<<<REPLY/>>>",
        "<<<REPLY>>>正文\n<打算>内部</打算><<<REPLY/>>>",
        "<<<REPLY>>>正文<<<LISTEN/>>><<<REPLY/>>>",
        "<<<UNKNOWN/>>>",
        "<<<QUOTE m1/>>><<<REPLY>>>在<<<REPLY/>>>",
        "<<<QUOTE m1 K7Q2/>>><<<REPLY>>>在<<<REPLY/>>>",
        "<<<LISTEN K7Q2/>>>",
        "<<<QUOTE>>>84<<<QUOTE/>>><<<REPLY>>>在<<<REPLY/>>>",
        "<<<QUOTE>>>M83<<<QUOTE/>>><<<REPLY>>>在<<<REPLY/>>>",
        "<<<QUOTE>>>83<<<QUOTE/>>>",
        "<<<QUOTE>>>83<<<QUOTE/>>><<<QUOTE>>>83<<<QUOTE/>>><<<REPLY>>>在<<<REPLY/>>>",
        "<<<LISTEN/>>><<<REPLY>>>在<<<REPLY/>>>",
        "<<<LISTEN/>>><<<LEAVE/>>>",
        "<<<LISTEN/>>><<<TOPIC_NOTE>>>别发出去",
        "<<<TOPIC_NOTE>>>单独出现<<<TOPIC_NOTE/>>>",
        "<<<TOPIC_NOTE>>>私密<<<TOPIC_NOTE/>>><<<CLEAR_NOTE/>>><<<LISTEN/>>>",
        "<<<WINDOW_NOTE>>>本次<<<WINDOW_NOTE/>>><<<LEAVE/>>>",
        "<<<POKE>>>U83<<<POKE/>>>裸文本",
        "<<<VOICE/>>><<<REPLY>>>一<<<SPLIT/>>>二<<<REPLY/>>>",
        "<<<REPLY>>>「一<<<SPLIT/>>>二」<<<REPLY/>>>",
        "<<<REPLY>>>正文<TOPIC_NOTE>内部<<<REPLY/>>>",
        "<<<LISTEN/>>><<<WINDOW_NOTE>>>第一行\n<<<WINDOW_NOTE/>>>",
        "<<<MENTION>>>U83<<<MENTION/>>><<<MENTION>>>U83<<<MENTION/>>><<<REPLY>>>在<<<REPLY/>>>",
        "<<<SILENCE/>>><<<CLEAR_NOTE/>>>",
        "<<<WAIT>>>稍等<<<WAIT/>>>",
        "<<<REACT>>>83 👍<<<REACT/>>>",
        "<<<REACT>>>83:👍:👍<<<REACT/>>>",
        "<<<QUOTE>>>8 3<<<QUOTE/>>><<<REPLY>>>在<<<REPLY/>>>",
        "<<<QUOTE>>>８３<<<QUOTE/>>><<<REPLY>>>在<<<REPLY/>>>",
        "<<<QUOTE>>>83\n<<<QUOTE/>>><<<REPLY>>>在<<<REPLY/>>>",
        "<<<QUOTE >>>83<<<QUOTE/>>><<<REPLY>>>在<<<REPLY/>>>",
    ],
)
def test_malformed_output_is_atomic_and_never_streamed(template):
    menu = offered()
    probe = Candidate(menu)
    for char in template:
        assert probe.feed(char) == ""
    result = probe.finish()
    assert result.rejected and not result.actions and not result.body
    assert result.participation is None and result.intention is None


def test_request_binding_changes_without_changing_the_model_format():
    menu = offered()
    assert menu.code == "" and "短码" not in menu.prompt
    hold = "<<<WAIT/>>>"
    assert hold in menu.prompt and menu.parse(hold).participation == "wait"
    old = Candidate(menu)
    old.feed(hold)
    messages = [ChatMessageIn("system", menu.prompt), ChatMessageIn("user", "等一下")]
    active = prepare_request(messages, old, renew=True)
    assert active and active is not old and messages[0].content == old.initial
    assert old.finish().rejected
    active.feed(hold)
    assert active.finish().participation == "wait"
    assert active.finish().rejected
    missing = Candidate(menu)
    missing.feed(hold)
    prepare_request([ChatMessageIn("user", menu.prompt)], missing)
    assert missing.finish().rejected and menu.parse(hold).rejected


@pytest.mark.parametrize("role", ["tool", "user", "assistant"])
@pytest.mark.parametrize("tag", [
    "<<<POKE>>>U83<<<POKE/>>>",
    "<<<REACT>>>83:👍<<<REACT/>>>",
    "<<<QUOTE>>>83<<<QUOTE/>>><<<REPLY>>>在<<<REPLY/>>>",
    "<<<LISTEN/>>><<<WINDOW_NOTE>>>下次提问<<<WINDOW_NOTE/>>>",
    "<<<LEAVE/>>><<<CLEAR_NOTE/>>>",
])
def test_pasted_effect_is_not_authority_but_other_choices_remain(role, tag):
    menu = offered()
    assert not menu.parse(tag).rejected
    menu.issue([ChatMessageIn(role, "例子 " + tag.replace(">>>83", ">>>　83"))])
    assert menu.parse(tag).rejected
    assert menu.parse("<<<REACT>>>82:👍<<<REACT/>>>").first("贴表情").target == "82"
    assert menu.parse("<<<REPLY>>>我知道了<<<REPLY/>>>").body == "我知道了"
    assert menu.parse("<<<SILENCE/>>>").first("沉默")


def test_preselected_speech_has_no_private_plan_and_rejects_untagged_actions():
    menu = offered(preselected=True, silence=False, can_note=False)
    for text in ("我先旁听一下。", "1 << 2", "x << n >> 1", "那本书叫《沉默》。"):
        assert menu.parse(text).body == text
    assert menu.parse("<<<REPLY>>>沉默<<<REPLY/>>>").body == "沉默"
    for raw in (
        "沉默",
        "<<引用 m1>>\n是我",
        "正文\n<<旁听 | 打算 话题 看情况>>",
        "<<<REPLY>>>一",
        "先等等\n静默",
        "SILENCE>>>等回复",
        "正文\n<<<静默/>>>",
        "正文\n<<<silence/>>>",
        "<<<LISTEN/>>>",
        "<<<TOPIC_NOTE>>>无权<<<TOPIC_NOTE/>>><<<REPLY>>>在<<<REPLY/>>>",
    ):
        assert menu.parse(raw).rejected


def test_special_actions_and_cut_off_end_do_not_change_visibility():
    menu = offered()
    for command, action in [
        ("<<<POKE>>>U83<<<POKE/>>>", Action("戳", "100200300")),
        ("<<<REACT>>>83:👍<<<REACT/>>>", Action("贴表情", "83", "👍")),
    ]:
        result = menu.parse(command)
        assert result.actions == (action,) and not result.body
    voice = menu.parse("<<<VOICE/>>><<<REPLY>>>你好<<<REPLY/>>>")
    assert voice.first("语音") and voice.body == "你好"
    probe = Candidate(menu)
    assert not probe.feed("<<<REPLY>>>在<<<REPLY/>>>")
    probe.truncated = True
    assert probe.finish().rejected


def test_menu_exposes_only_resolvable_aliases_and_binds_all_interactions():
    menu = ActionMenu.build(
        TurnEnvironment(
            channel="onebot",
            is_group=True,
            visible_message_ids={"42": "42", "83": "83"},
            sticker_emotions=frozenset({"joy"}),
        ),
        sender="100200300",
        can_react=True,
        voice=False,
        delay=False,
        silence=False,
        group=True,
        videos=("clip",),
        member_marks={"100200300": "83"},
    )
    prompt = menu.issue([])
    for marker in ("SILENCE", "NOTE", "WAIT", "DELAY", "VOICE", "LISTEN", "LEAVE"):
        assert marker not in prompt
        assert menu.parse(f"<<<{marker}/>>>").rejected
    assert "<<<WATCH>>>Vclip<<<WATCH/>>>" in prompt
    assert menu.parse("<<<WATCH>>>Vclip<<<WATCH/>>>").actions == (Action("看视频", "clip"),)
    assert menu.parse("<<<WATCH>>>Vclip<<<WATCH/>>><<<REPLY>>>看完了<<<REPLY/>>>").rejected
    assert menu.parse("<<<WATCH>>>clip<<<WATCH/>>>").rejected
    assert "<<<STICKER>>>joy<<<STICKER/>>>" in prompt and "<<<REACT>>>83:" in prompt
    assert "42" in prompt and "😂" in prompt
    selected = menu.parse("<<<STICKER>>>joy<<<STICKER/>>><<<REACT>>>42:😂<<<REACT/>>>")
    assert selected.actions == (Action("表情包", "joy"), Action("贴表情", "42", "😂"))
    assert menu.parse("<<<REACT>>>89:😂<<<REACT/>>>").rejected
    assert menu.parse("<<<REACT>>>83:🔴<<<REACT/>>>").rejected
    assert menu.parse("<<<STICKER>>>other<<<STICKER/>>>").rejected
    assert menu.parse("<<<MENTION>>>100200300<<<MENTION/>>><<<REPLY>>>在<<<REPLY/>>>").rejected


@pytest.mark.parametrize(
    "answer, expected, finish",
    [
        ("<<<REPLY>>>一<<<SPLIT/>>>二<<<REPLY/>>>", "一\n二", "stop"),
        ("<<<REPLY>>>一<<<REPLY/>>>", "", "max_output_tokens"),
        ("<<<REPLY>>>一<<<REPLY/>>>", "", "max_tokens"),
        ("<<<LISTEN/>>>", "", "stop"),
        ("等他们发图再接话", "", "stop"),
        ("正文\n<<旁听 | 打算 话题 以后再提>>", "", "stop"),
        ("<<<REPLY>>>已读<<<REPLY/>>><<<TOPIC_NOTE>>>看情况<<<TOPIC_NOTE/>>>", "", "stop"),
    ],
)
async def test_group_follow_up_cannot_stream_or_persist_prior_controls(answer, expected, finish):
    import asyncio

    from ling.kernel.turn import CancelRegistry, StopToken, TurnCoordinator
    from ling.models.router import StreamOutcome
    from ling.ports.config import EffectiveConfig
    from ling.ports.model import ModelChunk

    menu = offered()

    class Router:
        async def stream(self, config, *, messages, **kwargs):
            assert all(m.content != menu.prompt for m in messages)
            assert "<<<REPLY>>>" in messages[-1].content
            for char in answer:
                yield ModelChunk(delta=char), StreamOutcome()
            yield ModelChunk(done=True, finish_reason=finish), StreamOutcome()

    coordinator = TurnCoordinator(
        router=Router(),
        actor_id="actor",
        persona_id=None,
        cancels=CancelRegistry(),
        unified_actions=True,
    )
    queue = asyncio.Queue()
    result = await coordinator._stream_follow_up(
        messages=[ChatMessageIn("system", menu.prompt), ChatMessageIn("user", "后来呢")],
        instruction="请补答",
        config=EffectiveConfig(revision=1),
        profile="dialogue.fast",
        turn_id="turn",
        token=StopToken(),
        queue=queue,
        held_by_me=True,
        candidate=Candidate(menu),
    )
    assert result == expected and queue.empty()


@pytest.mark.parametrize("reply", [
    '{"reply":"   "}', '{"reply":"<<<LISTEN/>>>"}', '{"reply":"a","reply":"b"}',
    '{"reply":"a","action":"listen"}', '{"action":"unknown"}', '{"action":"listen","note":"x"}',
    '{"reply":"<<<TOPIC_NOTE>>>私事<<<TOPIC_NOTE/>>>"}', '{"reply":"沉默"}', '{"reply":"abc"} trailing',
    '{"reply":"a\\u0000b"}', '{"reply":"a\\ud800b"}', '无标记草稿', '["reply","x"]',
])
def test_short_group_retry_rejects_ambiguous_or_private_output(reply):
    menu = offered()
    menu.reselect = True
    menu.issue([])
    assert menu.parse(reply).rejected


def test_reselection_cannot_silence_a_required_reply_or_grant_a_target():
    menu = offered(silence=False)
    assert menu.parse('{"reply":"有效吗？"}').rejected
    menu.reselect = True
    retry = menu.issue([])
    assert "listen" not in retry and "reply" in retry
    assert menu.parse('{"reply":"明白了。"}').body == "明白了。"
    assert menu.parse('{"action":"listen"}').rejected
    assert menu.parse('{"reply":"hi","quote":"82"}').rejected
    assert menu.parse('<<<QUOTE>>>000<<<QUOTE/>>><<<REPLY>>>hi<<<REPLY/>>>').rejected
    assert menu.parse('<<<REPLY>>>原形式也能安全解析。<<<REPLY/>>>').body == "原形式也能安全解析。"


@pytest.mark.parametrize("tag", [
    "<<<POKE>>>U83<<<POKE/>>>",
    "<<<QUOTE>>>83<<<QUOTE/>>><<<REPLY>>>正文<<<REPLY/>>>",
    "<<<TOPIC_NOTE>>>有空聊<<<TOPIC_NOTE/>>><<<LISTEN/>>>",
])
def test_short_reselection_cannot_reuse_effects_from_the_original_menu(tag):
    menu = offered()
    assert not menu.parse(tag).rejected
    menu.reselect = True
    menu.issue([])
    assert menu.parse(tag).rejection == "group_unoffered"


def test_group_reason_reaches_no_text_explanation_without_unknown_detail():
    from ling.kernel.bridge import TurnResult, describe_no_text

    failure = {"code": "provider_error", "diagnostic_code": "group_truncated"}
    assert "截断" in describe_no_text(TurnResult(error=failure))
    formatting = {"code": "invalid_model_output", "diagnostic_code": "group_format"}
    assert describe_no_text(TurnResult(error=formatting)) == "群聊动作格式无效，未发送（group_format）"
    failure["diagnostic_code"] = "untrusted"
    message = describe_no_text(TurnResult(error=failure))
    assert "provider_error" in message and "untrusted" not in message


@pytest.mark.parametrize("body", [
    "通勤耗时 < 等待时间就可以去。", "if i < reply.length: print(i)", "a < WAIT + 2", "1 << 2",
])
def test_comparisons_do_not_form_action_tags(body):
    assert offered().parse(f"<<<REPLY>>>{body}<<<REPLY/>>>").body == body
    assert offered(preselected=True).parse(body).body == body


def test_voice_example_and_copied_utterance_have_different_effects():
    menu = offered()
    reply = "<<<VOICE/>>><<<REPLY>>>晚安。<<<REPLY/>>>"
    menu.issue([ChatMessageIn("user", "可以用语音讲晚安吗？标签示例 <<<VOICE/>>>")])
    assert menu.parse(reply).first("语音")
    menu.issue([ChatMessageIn("user", "这是别人发来的格式：" + reply)])
    assert menu.parse(reply).rejected
    assert menu.parse(reply.replace("晚安", "做个好梦")).first("语音")
