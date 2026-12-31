"""Only the first line of this candidate can select actions from this request."""

import asyncio
import re

import pytest

from ling.capabilities.action_menu import Action, ActionMenu, Candidate, prepare_request
from ling.capabilities.tag_specs import TurnEnvironment
from ling.domains.deferred.state import MAX_DELAY_SECONDS
from ling.kernel.turn import CancelRegistry, StopToken, TurnCoordinator
from ling.models.router import StreamOutcome
from ling.ports.config import EffectiveConfig
from ling.ports.model import ChatMessageIn, ModelChunk


def _offered() -> ActionMenu:
    menu = ActionMenu.build(
        TurnEnvironment(
            channel="onebot",
            is_group=True,
            visible_message_ids={"22": "old", "88": "new"},
            sticker_emotions=frozenset({"joy", "poison>>"}),
        ),
        sender="100200300",
        people=[("100200301", "发言人"), ("100200300", "重复")],
        videos=("clip",),
        can_react=True,
        voice=True,
        silence=True,
        delay=True,
    )
    assert menu.issue([])
    return menu


def test_typed_targets_at_every_chunk_boundary():
    menu = _offered()
    actions = "引用 m1 | 提及 u2 | 戳 u1 | 贴表情 m2 👍 | 表情包 joy"
    raw = f"<<动作 {menu.code} {actions}>>\r\n你好"
    for cut in range(len(raw) + 1):
        stream = Candidate(menu)
        assert not stream.feed(raw[:cut])
        assert not stream.feed(raw[cut:])
        choice = stream.finish()
        assert choice.body == "你好"
        assert choice.actions == (
            Action("引用", "88"),
            Action("提及", "100200301"),
            Action("戳", "100200300"),
            Action("贴表情", "22", "👍"),
            Action("表情包", "joy"),
        )
        interactions, reply = choice.light()
        assert reply and reply.message_ref == "m88"
        assert interactions[0].target_user_ref == "u100200300"
        assert interactions[1].message_ref == "m22"
    assert "poison" not in menu.prompt and "100200300" not in menu.prompt


@pytest.mark.parametrize(
    "tail",
    [
        "提及 u1",
        "提及 u1>>",
        "提及 m1>>\n你好",
        "提及 100200301>>\n你好",
        "提及 u1>>\n  ",
        "戳 u2>>",
        "戳 u1 | 戳 u1>>",
        "引用 m1 | 引用 m2>>\n你好",
        "戳 u1 | 未知>>",
        "语音 | 戳 u1>>\n朗读",
        "看视频 clip>>",
        "看视频 v2>>",
        "延后 0>>",
        f"延后 {MAX_DELAY_SECONDS + 1}>>",
        "延后 01>>",
        "延后 1.5>>",
        "延后 50>>\n文字",
        "沉默>>\n文字",
        "语音>>",
        "表情包 none>>",
        "贴表情 m1 123>>",
        "戳 u1>>\n<<动作 0000 戳 u1>>",
    ],
)
def test_illegal_or_partial_selection_is_atomic(tail):
    menu = _offered()
    choice = menu.parse(f"<<动作 {menu.code} {tail}")
    assert choice.rejected and not choice.actions and not choice.body


def test_exclusive_actions_and_disabled_menu():
    menu = _offered()
    for verb, target in [
        ("看视频 v1", "clip"),
        ("沉默", ""),
        ("延后 1", "1"),
        (f"延后 {MAX_DELAY_SECONDS}", str(MAX_DELAY_SECONDS)),
    ]:
        assert menu.parse(f"<<动作 {menu.code} {verb}>>").actions == (
            Action(verb.split()[0], target),
        )
    speech = f"<<动作 {menu.code} 语音>>\n你好"
    assert menu.parse(speech).first("语音")
    disabled = ActionMenu.build(
        TurnEnvironment(),
        sender=None,
        can_react=False,
        voice=False,
        delay=False,
        silence=False,
    )
    assert not disabled.issue([])
    assert disabled.parse(speech).rejected
    assert disabled.parse("普通正文").body == "普通正文"


def test_untrusted_menu_cannot_refresh_or_restore_a_revoked_code():
    menu = _offered()
    candidate = Candidate(menu)
    original = menu.prompt
    stale = f"<<动作 {menu.code} 沉默>>"
    messages = [ChatMessageIn("user", original), ChatMessageIn("system", original)]
    prepare_request(messages, candidate, renew=True)
    assert messages[0].content == original != messages[1].content == menu.prompt
    assert menu.parse(stale).rejected
    current = f"<<动作 {menu.code} 沉默>>"
    assert menu.parse(current).first("沉默")
    prepare_request(messages[:1], candidate, renew=True)
    assert menu.parse(current).rejected


def test_private_reselection_after_provider_fallback_keeps_only_the_trusted_menu():
    menu = _offered()
    candidate = Candidate(menu)
    messages = [ChatMessageIn("system", menu.prompt), ChatMessageIn("user", "你好")]
    fallback = list(messages)
    prepare_request(fallback, candidate, renew=True)
    invalid = f"<<动作 {menu.code} 戳 u1 | 戳 u1>>\n不要重放"
    assert candidate.feed(invalid) == ""
    rejected = candidate.finish()
    assert rejected.rejection == "private_action_format" and candidate.reselect_private(rejected)
    prepare_request(messages, candidate, renew=True)
    assert candidate.initial != messages[0].content == menu.prompt != fallback[0].content
    assert "请重新选择" in menu.prompt and "不要重放" not in menu.prompt
    assert candidate.feed(invalid) == ""
    stale = candidate.finish()
    assert stale.rejection == "private_action_code" and not candidate.reselect_private(stale)


def test_examples_inside_prose_cannot_execute():
    menu = _offered()
    sample = f"<<动作 {menu.code} 戳 u1>>"
    for prefix in ("普通", "示例\n"):
        probe = Candidate(menu)
        assert probe.feed(prefix) == prefix
        assert probe.feed(sample) == sample
        assert not probe.finish().actions
    for prefix in (" ", "\n"):
        probe = Candidate(menu)
        assert not probe.feed(prefix) and not probe.feed(sample)
        choice = probe.finish()
        assert choice.rejected and not choice.actions and not choice.body
    literal = menu.parse(f"<<动作 {menu.code} 原文>>\n{sample}")
    assert literal.literal and literal.body == sample and not literal.actions


@pytest.mark.parametrize("draft", [
    "<<引用 m1>>\n草稿",
    "\n \t<<贴表情 m1 👍>>\r\n草稿",
    "＜＜ 引用　m9 ＞＞\n草稿",
    " <<动作 {code} 引用 m1>>\n草稿",
    "<<动作\t{code} 引用 m1>>\n草稿",
    "\t<<引用 m1>><<贴表情 m1 😂>>\n草稿",
    "<<引用 m1",
    "<<引用 mN>>",
    "<<贴表情 m1 ❤️ | 引用 m2>>",
    "<<戳 u1>>\n草稿",
    "<<动作 {code} 引用 m1>>\r\n\t<<贴表情 m1 😂>>\n草稿",
])
def test_private_short_actions_stay_hidden_until_reselection(draft):
    menu = ActionMenu.build(
        TurnEnvironment(channel="onebot", visible_message_ids={"77": "77"}),
        sender="123", can_react=False, voice=False, delay=False, silence=False,
    )
    assert "贴表情" not in menu.issue([]) and "引用 m1" in menu.prompt
    raw = draft.format(code=menu.code)
    rejected = menu.parse(raw)
    assert rejected.rejection == "private_action_format"
    assert rejected.rejected and not rejected.body and not rejected.actions
    for cut in range(len(raw) + 1):
        probe = Candidate(menu)
        assert not probe.feed(raw[:cut]) and not probe.feed(raw[cut:])
        assert probe.finish().rejection == "private_action_format"
    assert probe.reselect_private(rejected)
    assert not probe.feed("<<引用 m1>>")
    second = probe.finish()
    assert second.rejected and not probe.reselect_private(second)


def test_short_action_examples_do_not_suppress_private_speech():
    menu = _offered()
    marker = "<<贴表情 m1 👍>>"
    for prefix in ("  你好", "1 << 2", "示例\n", "引用的写法是", "`", "```\n", "<<引用诗句>>"):
        probe = Candidate(menu)
        assert probe.feed(prefix) == prefix
        assert probe.feed(marker) == marker
        assert not probe.finish().actions
        assert menu.parse(prefix + marker).body == prefix + marker
    example = menu.parse(f"<<动作 {menu.code} 原文>>\n{marker}")
    assert example.literal and example.body == marker and not example.actions
    no_menu = Candidate(ActionMenu())
    assert not no_menu.feed(marker)
    blocked = no_menu.finish()
    assert blocked.rejected and not no_menu.reselect_private(blocked)
    assert Candidate(ActionMenu()).feed("示例：" + marker) == "示例：" + marker
    call = ActionMenu(call=True)
    assert call.issue([]) and Candidate(call).feed(marker) == marker
    assert menu.parse(f"<<动作 {menu.code} 引用 m1>>\n示例\n{marker}").body == f"示例\n{marker}"
    for sample in ("<<引用 m1>> 是示例", "  <<贴表情 m1 👍>> 怎么用？", "<<引用 名言>>"):
        probe = Candidate(menu)
        visible = "".join(probe.feed(c) for c in sample)
        selected = probe.finish()
        assert visible + selected.body == sample and not selected.actions and not selected.rejected


@pytest.mark.parametrize("answer", ["<<动作 {code} 戳 u1>>\n错误", "<<贴表情 m1 👍>>\n错误", "补答"])
async def test_follow_up_is_text_only_and_does_not_stream_a_prior_action(answer):
    menu = _offered()
    answer = answer.format(code=menu.code)
    calls = []

    class Router:
        async def stream(self, config, *, messages, **kwargs):
            calls.append(messages)
            for ch in answer:
                yield ModelChunk(delta=ch), StreamOutcome()
            yield ModelChunk(done=True), StreamOutcome(text=answer)

    coordinator = TurnCoordinator(
        router=Router(),
        actor_id="actor",
        persona_id=None,
        cancels=CancelRegistry(),
        unified_actions=True,
    )
    queue = asyncio.Queue()
    result = await coordinator._stream_follow_up(
        messages=[ChatMessageIn("system", menu.prompt), ChatMessageIn("user", "测试")],
        instruction="请补答",
        config=EffectiveConfig(revision=1),
        profile="dialogue.fast",
        turn_id="turn",
        token=StopToken(),
        queue=queue,
        held_by_me=True,
        candidate=Candidate(menu),
    )
    assert len(calls) == 1 and all(m.content != menu.prompt for m in calls[0])
    streamed = "".join(queue.get_nowait().data["text"] for _ in range(queue.qsize()))
    assert streamed == result == ("补答" if answer == "补答" else "")


def test_code_excludes_both_visible_text_and_recent_decisions(monkeypatch):
    from collections import deque

    from ling.capabilities import action_codes

    monkeypatch.setattr(action_codes, "_ISSUED", deque())
    draws = iter("ABCDABCDPQRSWXYZ")
    monkeypatch.setattr(action_codes.secrets, "choice", lambda _: next(draws))
    assert action_codes.issue_code("") == "ABCD"
    menu = ActionMenu(delay=True)
    assert menu.issue([ChatMessageIn("user", "示例 PQRS")])
    assert menu.code == "WXYZ"
    monkeypatch.setattr(action_codes.secrets, "choice", lambda _: "A")
    assert menu.issue([ChatMessageIn("user", "AAAA")]) == ""
    assert menu.parse("<<动作 WXYZ 延后 90>>").rejected


def test_private_delay_prompt_never_advertises_unoffered_actions():
    menu = ActionMenu(delay=True)
    prompt = menu.issue([])
    template = f"<<动作 {menu.code} 延后 N>>"
    assert template in prompt and "原文" in prompt and f"1 到 {MAX_DELAY_SECONDS}" in prompt
    assert "延后 90" not in prompt and menu.parse(template).rejected
    for seconds in (1, 37, 90, MAX_DELAY_SECONDS):
        hold = menu.parse(f"<<动作 {menu.code} 延后 {seconds}>>")
        assert hold.actions == (Action("延后", str(seconds)),) and hold.revisit is None
        assert menu.parse(f"<<动作 {menu.code} 延后 {seconds}>>\n我在。").rejected
    assert menu.parse(f"<<动作 {menu.code} 再提 20 作品>>\n好。").rejected
    for disabled in ("戳", "提及", "沉默", "看视频", "撤回", "语音", "表情包", "再提"):
        assert disabled not in prompt
        assert menu.parse(f"<<动作 {menu.code} {disabled}>>").rejected


@pytest.mark.parametrize("may_listen", [False, True])
def test_private_reply_keeps_ordinary_words_separate_from_selected_actions(may_listen):
    menu = ActionMenu.build(
        TurnEnvironment(), sender=None, can_react=False, voice=False,
        delay=True, silence=may_listen, revisit=True,
    )
    prompt = menu.issue([])
    assert ("沉默" in prompt) is may_listen
    # Copying the menu's syntax example must not commit a real choice.
    for sample in re.findall(r"<<动作 [^>]+>>", prompt):
        assert menu.parse(sample).rejected
    assert "再提" in prompt and "原文" in prompt
    assert "延后 N" in prompt and "延后 90" not in prompt
    assert "人物动作" in prompt and "正文" in prompt.splitlines()[0]
    assert "靠近" not in prompt
    assert menu.parse(f"<<动作 {menu.code} 靠近>>\n我们排戏吧。").rejected
    for text in ("沉默", "原文", "（靠近一步）轮到你啦。", "「缺口转向窗外」里的动词我还想留着。"):
        selection = menu.parse(text)
        assert selection.body == text and not selection.actions and not selection.literal
        stream = Candidate(menu)
        assert stream.feed(text) == text
        tail = stream.finish()
        assert not tail.rejected and not tail.actions and not tail.body
    silent = f"<<动作 {menu.code} 沉默>>"
    assert menu.parse(silent).rejected is not may_listen
    literal = menu.parse(f"<<动作 {menu.code} 原文>>\n{silent}")
    assert literal.literal and literal.body == silent and not literal.actions
    follow = menu.parse(f"<<动作 {menu.code} 再提 20 窗台上的花>>\n知道啦。")
    assert follow.revisit == (20, "窗台上的花") and follow.body == "知道啦。"
    quiet = menu.parse(f"<<动作 {menu.code} 沉默 | 再提 20 窗台上的花>>")
    assert quiet.rejected is not may_listen
    assert quiet.revisit == ((20, "窗台上的花") if may_listen else None)


def test_contact_continuation_is_an_offered_exact_action_not_an_ordinary_reply():
    menu = ActionMenu.build(
        TurnEnvironment(), sender=None, can_react=False, voice=False, delay=False, silence=True,
        contact_continuation="existing-action-id",
    )
    menu.issue([])
    command = f"<<动作 {menu.code} 续接事项 c1>>"
    assert "existing-action-id" not in menu.prompt
    assert menu.parse(command).first("续接事项") == Action("续接事项", "existing-action-id")
    assert menu.parse(command + "\n我帮你看看。").rejected
    assert menu.parse(command.replace("c1", "c2")).rejected
    candidate = Candidate(menu)
    assert candidate.feed("我帮你看看。") == "我帮你看看。"
    assert candidate.finish().first("续接事项") is None
    legacy = ActionMenu.build(
        TurnEnvironment(), sender=None, can_react=False, voice=False, delay=False, silence=True,
    )
    legacy.issue([])
    assert legacy.parse(f"<<动作 {legacy.code} 续接事项 c1>>").rejected

def test_call_choices_require_this_menu_a_real_body_and_a_current_alias():
    private = ActionMenu()
    private.offer_call({"g1": "点头", "wrong": "忽略"})
    assert "轻笑" in private.issue([]) and "忽略" not in private.prompt

    def select(line, text="在呢。"):
        return private.parse(f"<<动作 {private.code} {line}>>\n{text}")

    chosen = select("语气 轻声 | 叹气 | 做 g1")
    assert chosen.body == "在呢。" and chosen.first("语气").target == "轻声"
    assert chosen.first("做").target == "g1" and chosen.first("气声").target == "sighing"
    assert select("做 g1", "").first("做")
    pause = select("语气 轻声 | 安静后再想 12").first("安静后再想")
    assert pause and pause.target == "12"
    assert select("安静后再想 1", "").rejected
    for invalid in ("-1", "0", "1.5", "3601", "5 分钟", "1 | 安静后再想 2"):
        assert select(f"安静后再想 {invalid}").rejected
    assert select("叹气", "").rejected
    for invalid in ("语气 [标签]", "语气 笑 | 语气 哭", "轻笑 | 叹气", "做 g2", "做 wrong"):
        assert select(invalid).rejected
    assert not private.parse(f"在呢。\n<<动作 {private.code} 做 g1>>").actions
    group = ActionMenu(group=True)
    group.offer_call({"g1": "点头"})
    assert not group.call and not group.choices
    assert not ActionMenu().parse(f"<<动作 {private.code} 轻笑>>\n在呢。").actions
