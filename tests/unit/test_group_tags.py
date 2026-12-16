"""A group reply is public only after its complete envelope has been checked."""

import pytest

from ling.capabilities.action_menu import Action, ActionMenu, Candidate, prepare_request
from ling.capabilities.chunking import plan_parts
from ling.capabilities.tag_specs import TurnEnvironment
from ling.ports.model import ChatMessageIn


def offered(*, preselected=False, can_note=True, silence=True):
    menu = ActionMenu.build(
        TurnEnvironment(channel="onebot", is_group=True, visible_message_ids={"83": "77083"}),
        sender="100200300",
        people=[("100200301", "另一位")],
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


def test_complete_reply_only_with_real_quote_and_multiple_bubbles():
    menu = offered()
    quote = f"<<<QUOTE m1 {menu.code}/>>>"
    assert quote in menu.prompt and "<<<SPLIT/>>>" in menu.prompt and "<<动作 " not in menu.prompt
    raw = f"{quote}<<<MENTION u2 {menu.code}/>>>\n<<<REPLY>>>关不了呀。<<<SPLIT/>>>我又不是开关。<<<REPLY/>>>"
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
        "<<<REPLY>>>正文<<<LISTEN {code}/>>><<<REPLY/>>>",
        "<<<UNKNOWN {code}/>>>",
        "<<<QUOTE m1/>>><<<REPLY>>>在<<<REPLY/>>>",
        "<<<QUOTE m2 {code}/>>><<<REPLY>>>在<<<REPLY/>>>",
        "<<<QUOTE m1 {code}/>>>",
        "<<<QUOTE m1 {code}/>>><<<QUOTE m1 {code}/>>><<<REPLY>>>在<<<REPLY/>>>",
        "<<<LISTEN {code}/>>><<<REPLY>>>在<<<REPLY/>>>",
        "<<<LISTEN {code}/>>><<<LEAVE {code}/>>>",
        "<<<LISTEN {code}/>>><<<NOTE TOPIC {code}>>>别发出去",
        "<<<NOTE TOPIC {code}>>>单独出现<<<NOTE/>>>",
        "<<<NOTE TOPIC {code}>>>私密<<<NOTE/>>><<<CLEAR_NOTE {code}/>>><<<LISTEN {code}/>>>",
        "<<<POKE u1 {code}/>>>裸文本",
        "<<<VOICE {code}/>>><<<REPLY>>>一<<<SPLIT/>>>二<<<REPLY/>>>",
    ],
)
def test_malformed_output_is_atomic_and_never_streamed(template):
    menu = offered()
    probe = Candidate(menu)
    for char in template.format(code=menu.code):
        assert probe.feed(char) == ""
    result = probe.finish()
    assert result.rejected and not result.actions and not result.body
    assert result.participation is None and result.intention is None


def test_action_binding_changes_on_retry_and_vanishes_without_trusted_menu():
    menu = offered()
    hold = f"<<<WAIT {menu.code}/>>>"
    assert menu.parse(hold).participation == "wait"
    probe = Candidate(menu)
    messages = [ChatMessageIn("system", menu.prompt), ChatMessageIn("user", hold)]
    prepare_request(messages, probe, renew=True)
    assert menu.parse(hold).rejected and messages[-1].content == hold
    current = f"<<<WAIT {menu.code}/>>>"
    assert current in messages[0].content and menu.parse(current).participation == "wait"
    prepare_request(messages[1:], probe)
    assert menu.parse(current).rejected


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
        f"<<<LISTEN {menu.code}/>>>",
        f"<<<NOTE TOPIC {menu.code}>>>无权<<<NOTE/>>><<<REPLY>>>在<<<REPLY/>>>",
    ):
        assert menu.parse(raw).rejected


def test_special_actions_and_cut_off_end_do_not_change_visibility():
    menu = offered()
    for command, action in [
        ("POKE u1", Action("戳", "100200300")),
        ("REACT m1 👍", Action("贴表情", "83", "👍")),
    ]:
        result = menu.parse(f"<<<{command} {menu.code}/>>>")
        assert result.actions == (action,) and not result.body
    voice = menu.parse(f"<<<VOICE {menu.code}/>>><<<REPLY>>>你好<<<REPLY/>>>")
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
            visible_message_ids={"42": "70042", "83": "70083"},
            sticker_emotions=frozenset({"joy"}),
        ),
        sender="100200300",
        can_react=True,
        voice=False,
        delay=False,
        silence=False,
        group=True,
        videos=("clip",),
    )
    prompt = menu.issue([])
    code = menu.code
    for marker in ("SILENCE", "NOTE", "WAIT", "DELAY", "VOICE", "LISTEN", "LEAVE"):
        assert marker not in prompt
        assert menu.parse(f"<<<{marker} {code}/>>>").rejected
    assert f"<<<WATCH v1 {code}/>>>" in prompt
    assert menu.parse(f"<<<WATCH v1 {code}/>>>").actions == (Action("看视频", "clip"),)
    assert menu.parse(f"<<<WATCH v1 {code}/>>><<<REPLY>>>看完了<<<REPLY/>>>").rejected
    assert menu.parse(f"<<<WATCH clip {code}/>>>").rejected
    assert "STICKER joy" in prompt and "REACT m1" in prompt
    assert "m2" in prompt and "😂" in prompt
    selected = menu.parse(f"<<<STICKER joy {code}/>>><<<REACT m2 😂 {code}/>>>")
    assert selected.actions == (Action("表情包", "joy"), Action("贴表情", "42", "😂"))
    assert menu.parse(f"<<<REACT m3 😂 {code}/>>>").rejected
    assert menu.parse(f"<<<REACT m1 🔴 {code}/>>>").rejected
    assert menu.parse(f"<<<STICKER other {code}/>>>").rejected
    assert menu.parse(f"<<<MENTION 100200300 {code}/>>><<<REPLY>>>在<<<REPLY/>>>").rejected


@pytest.mark.parametrize(
    "answer, expected",
    [
        ("<<<REPLY>>>一<<<SPLIT/>>>二<<<REPLY/>>>", "一\n二"),
        ("<<<LISTEN {code}/>>>", ""),
        ("正文\n<<旁听 | 打算 话题 以后再提>>", ""),
        ("<<<REPLY>>>已读<<<REPLY/>>><<<NOTE TOPIC {code}>>>看情况<<<NOTE/>>>", ""),
    ],
)
async def test_group_follow_up_cannot_stream_or_persist_prior_controls(answer, expected):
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
            for char in answer.format(code=menu.code):
                yield ModelChunk(delta=char), StreamOutcome()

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
