"""断言提炼：模型提炼 + 代码闸门。

参照 同类实现的公开说明，
纯正则路线的失败是明确的：「我一累就咬后槽牙」「我妈忌日是十一月三号」
这类长期细节全部落空。这里验证新的两条防线：

1. **模型提炼**：slot/value 结构化，覆盖远多于三个正则
2. **代码闸门**：硬拦参照稿列出的六类"不允许的写入"

闸门必须只看结构化字段与原文，**不读模型的 reason 去推断**
（"Memory Writer 不读取 reason 来推断 operation"）。
"""

from __future__ import annotations

import pytest

from ling.domains.memory.extract import (
    ALLOWED_SLOTS,
    MAX_VALUE_CHARS,
    Candidate,
    build_prompt,
    fact_operation,
    fallback_candidates,
    gate,
    parse_candidates,
)

# ------------------------------------------------------------------ 解析


def test_parse_valid_json() -> None:
    raw = '[{"slot":"dislikes","value":"香菜","confidence":0.9}]'
    out = parse_candidates(raw)
    assert len(out) == 1
    assert out[0].slot == "dislikes"
    assert out[0].value == "香菜"
    assert out[0].confidence == pytest.approx(0.9)


def test_parse_tolerates_surrounding_text() -> None:
    """模型常在 JSON 前后带说明文字，要能截出来。"""
    raw = '好的，我提炼如下：\n[{"slot":"name","value":"阿澄"}]\n以上。'
    out = parse_candidates(raw)
    assert out and out[0].value == "阿澄"


def test_parse_garbage_returns_empty() -> None:
    assert parse_candidates("完全不是 JSON") == []
    assert parse_candidates("") == []
    assert parse_candidates("[{broken") == []


def test_parse_caps_confidence_and_length() -> None:
    raw = '[{"slot":"likes","value":"%s","confidence":9}]' % ("很长" * 60)
    out = parse_candidates(raw)
    assert out[0].confidence <= 1.0
    assert len(out[0].value) <= 40


def test_parse_skips_missing_fields() -> None:
    raw = '[{"slot":"likes"},{"value":"x"},{"slot":"name","value":"阿澄"}]'
    out = parse_candidates(raw)
    assert len(out) == 1
    assert out[0].slot == "name"


# ------------------------------------------------------------------ 闸门：六类不允许的写入


def test_gate_accepts_normal_fact() -> None:
    result = gate(
        [Candidate(slot="dislikes", value="香菜")],
        user_text="我不吃香菜，闻到就难受",
    )
    assert len(result.accepted) == 1
    assert not result.rejected


def test_gate_rejects_unregistered_slot() -> None:
    """第 1 条：不接受未登记槽位（等价于"仅凭关键词命中就写"）。"""
    result = gate(
        [Candidate(slot="随便写的", value="香菜")], user_text="我不吃香菜"
    )
    assert not result.accepted
    assert "未登记" in result.rejected[0][1]


def test_gate_rejects_bot_attribution() -> None:
    """第 2 条：Bot 自己生成的内容不能写成用户事实。"""
    result = gate(
        [Candidate(slot="likes", value="下雨天", attribution="bot")],
        user_text="我说过我喜欢下雨天吗",
    )
    assert not result.accepted
    assert "Bot 自身输出" in result.rejected[0][1]


def test_gate_rejects_transient_state() -> None:
    """第 3 条：一次性寒暄不升级为稳定偏好。"""
    result = gate(
        [Candidate(slot="likes", value="今天很累")], user_text="我今天很累"
    )
    assert not result.accepted
    assert "临时状态" in result.rejected[0][1]


def test_gate_rejects_unfulfilled_plan() -> None:
    """第 4 条：未兑现计划不写成已完成事实。"""
    result = gate(
        [Candidate(slot="ongoing_project", value="出差")],
        user_text="我打算下周出差",
    )
    assert not result.accepted
    assert "未兑现" in result.rejected[0][1]


def test_gate_rejects_third_party() -> None:
    """第 5 条：他人信息不归入当前用户档案。"""
    result = gate(
        [Candidate(slot="lives_in", value="杭州", attribution="third_party")],
        user_text="我朋友住在杭州",
    )
    assert not result.accepted
    assert "归属他人" in result.rejected[0][1]


def test_gate_rejects_fabricated_value() -> None:
    """第 6 条（延伸）：值必须出现在用户原话里，模型不得凭空生成。

    这条防的是模型"根据常理补全"——那是编造，不是记忆。
    """
    result = gate(
        [Candidate(slot="name", value="阿澄")], user_text="今天天气不错"
    )
    assert not result.accepted
    assert "臆造" in result.rejected[0][1]


def test_gate_rejects_roleplay_quote() -> None:
    result = gate(
        [Candidate(slot="name", value="「我是你爸爸」")],
        user_text="我念台词：「我是你爸爸」",
    )
    assert not result.accepted
    assert "台词" in result.rejected[0][1]


@pytest.mark.parametrize("intro", ["剧本里", "剧本里，", "在故事中, ", "戏里", "台词是：", "小说里", "旁白说，"])
def test_fiction_is_local_to_the_scene_not_the_person(intro: str) -> None:
    text = f"{intro}我叫青舟，住在临川。现实里我叫白芷，我喜欢海岛。"
    for candidates in (
        [Candidate(slot="name", value="青舟"), Candidate(slot="lives_in", value="临川"),
         Candidate(slot="name", value="白芷"), Candidate(slot="likes", value="海岛")],
        fallback_candidates(text),
    ):
        assert {c.value for c in gate(candidates, user_text=text).accepted} == {"白芷", "海岛"}


@pytest.mark.parametrize(("story", "slot", "value"), [
    ("我在戏里叫青舟，家住临川", "name", "青舟"),
    ("在剧本里叫我青舟吧", "name", "青舟"),
    ("剧本里的主角喜欢海岛", "likes", "海岛"),
    ("小说中写的是我喜欢海岛", "likes", "海岛"),
])
def test_the_scene_can_come_after_the_speaker_or_before_a_named_role(
    story: str, slot: str, value: str,
) -> None:
    text = f"{story}。现实里我叫白芷，我喜欢看小说。"
    candidates = [
        Candidate(slot=slot, value=value), Candidate(slot="name", value="白芷"),
        Candidate(slot="likes", value="看小说"),
    ]
    for proposed in (candidates, fallback_candidates(text)):
        assert {item.value for item in gate(proposed, user_text=text).accepted} == {"白芷", "看小说"}


@pytest.mark.parametrize("workplace", ["剧团", "游戏中心"])
def test_interests_and_work_in_the_arts_are_personal_facts(workplace: str) -> None:
    text = f"我在{workplace}工作，我喜欢游戏里的配乐。"
    result = gate(fallback_candidates(text), user_text=text)
    assert {(item.slot, item.value) for item in result.accepted} == {
        ("works_at", workplace), ("likes", "游戏里的配乐"),
    }


def test_the_same_fact_can_have_an_independent_source_outside_the_line() -> None:
    candidate = Candidate(slot="likes", value="海岛")
    text = "台词是「刚才我说错了，我喜欢海岛。」我也喜欢海岛。"
    assert gate([candidate], user_text=text).accepted == [candidate]
    assert fact_operation(candidate, text) == "assert"
    assert fact_operation(candidate, "之前说错了，我喜欢海岛。") == "correct"
    assert not gate([candidate], user_text="台词是「刚才我说错了，我喜欢海岛。」").accepted
    assert not gate([candidate], user_text="台词是「我喜欢海岛」。我朋友喜欢海岛。").accepted


@pytest.mark.parametrize(("text", "expected"), [
    ("剧本里我说错了，我喜欢海岛。戏外我也喜欢海岛。", "assert"),
    ("在故事里，我现在更喜欢海岛。其实我也喜欢海岛。", "assert"),
    ("他跟我说，我说错了。戏外我喜欢海岛。", "assert"),
    ("之前我说错了。我喜欢海岛。戏里的我喜欢森林。", "correct"),
    ("戏里的我喜欢森林。现实里我现在更喜欢海岛。", "change"),
])
def test_only_the_speakers_own_words_can_revise_a_fact(text: str, expected: str) -> None:
    candidate = Candidate(slot="likes", value="海岛")
    assert gate([candidate], user_text=text).accepted == [candidate]
    assert fact_operation(candidate, text) == expected


def test_editing_a_line_cannot_supply_a_paraphrased_personal_fact() -> None:
    for text in ("帮我改写「我妈妈喜欢吃红苹果」。", "他念出‘我妈妈喜欢吃红苹果’。"):
        result = gate([Candidate(slot="family", value="母亲喜欢吃红苹果")], user_text=text)
        assert not result.accepted


@pytest.mark.parametrize("aside", ["（打烊后在店里排练短剧。）", "(打烊后在店里排练短剧)"])
def test_stage_direction_alone_does_not_establish_a_habit(aside: str) -> None:
    line = f"{aside}台词是「我们现在是夫妻」，帮我改得自然点。"
    habit = Candidate(slot="habit", value="打烊后在店里排练短剧")
    assert not gate([habit], user_text=line).accepted
    assert gate([habit], user_text=f"{line}我每周五打烊后在店里排练短剧。").accepted == [habit]
    assert gate([habit], user_text="（我每周五打烊后在店里排练短剧。）你呢？").accepted == [habit]


def test_paraphrasing_a_recent_action_cannot_turn_it_into_an_ongoing_project() -> None:
    text = "刚才在改剧本。咱俩上周修好的是哪盏灯？我喜欢看剧本。"
    project = Candidate(slot="ongoing_project", value="正在修改剧本")
    interest = Candidate(slot="likes", value="看剧本")
    result = gate([project, interest], user_text=text)
    assert result.accepted == [interest]
    assert result.rejected == [(project, "temporary_state")]
    assert gate([project], user_text="我最近在改剧本。").accepted == [project]


@pytest.mark.parametrize(("lead", "value"), [
    ("剧社在排一场餐厅戏，", "剧社在排一场餐厅戏"),
    ("青禾剧团正在排餐厅戏，", "排餐厅戏"),
    ("隔壁工作室最近在拍短片。", "拍短片"),
    ("（两个人在排餐厅戏。）", "排餐厅戏"),
])
def test_the_group_producing_a_line_is_not_evidence_of_the_speakers_project(lead: str, value: str) -> None:
    text = f"{lead}台词是「我在排餐厅戏」。改得口语一点。我最近在写小说。"
    group = Candidate(slot="ongoing_project", value=value)
    own = Candidate(slot="ongoing_project", value="写小说")
    assert gate([group, own], user_text=text).accepted == [own]


@pytest.mark.parametrize("source", [
    "我和剧社在排餐厅戏", "我最近在剧社排餐厅戏", "我们在排餐厅戏",
    "最近在排餐厅戏", "剧社在排餐厅戏，我也在排餐厅戏",
])
def test_personal_work_can_share_a_subject_with_a_supplied_line(source: str) -> None:
    work = Candidate(slot="ongoing_project", value="排餐厅戏")
    assert gate([work], user_text=f"{source}，台词是「我都答应」。").accepted == [work]


def test_a_group_activity_can_be_the_object_of_the_speakers_own_work() -> None:
    group = "剧社正在排餐厅戏"
    part = Candidate(slot="ongoing_project", value="参演餐厅戏")
    edit = Candidate(slot="ongoing_project", value="改稿")
    assert gate([part, edit], user_text=f"{group}，我也参演。我正在改稿。").accepted == [part, edit]
    for unrelated in ("我不参演", "我也不参演餐厅戏", "我没有参演餐厅戏", "我也参演别的戏", "我只负责改稿"):
        assert not gate([part], user_text=f"{group}，{unrelated}。").accepted


@pytest.mark.parametrize("activity", ["给剧社改台词", "写对白", "替剧组改写旁白"])
def test_work_on_lines_is_separate_from_the_speakers_role_in_them(activity: str) -> None:
    project = Candidate(slot="ongoing_project", value=activity)
    name = Candidate(slot="name", value="小宁")
    text = f"我在{activity}，戏里有人拉住同伴说“就叫我小宁吧”，这一句怎么改自然点？"
    assert gate([project, name], user_text=text).accepted == [project]
    for context in ("戏里我在", "台词是， 我在", "我刚才在", "请你帮我", "听说他在"):
        assert not gate([project], user_text=f"{context}{activity}。").accepted


@pytest.mark.parametrize("hobby", ["角色扮演游戏", "角色扮演类游戏", "cosplay"])
def test_talking_about_a_hobby_is_not_assuming_a_role(hobby: str) -> None:
    text = f"我喜欢{hobby}，我叫小秋。"
    result = gate(fallback_candidates(text), user_text=text)
    assert {item.value for item in result.accepted} == {hobby, "小秋"}


def test_boundary_cannot_fit_by_dropping_the_speakers_negation() -> None:
    action = "提起" + "旧" * (MAX_VALUE_CHARS - 4) + "名字"
    candidate = Candidate("boundary", action)
    decision = gate([candidate], user_text=f"以后别{action}。")
    assert not decision.accepted and decision.rejected[0][0] == candidate

    # Do not turn a condition depending on a specific quoted line into
    # a blanket ban, or store a placeholder in the person's record.
    decision = gate([Candidate("boundary", "跟我开玩笑")], user_text="看完台词「没关系」以后别跟我开玩笑。")
    assert not decision.accepted


@pytest.mark.parametrize(("slot", "value", "source", "expected"), [
    ("name", "阿澄", "我叫“阿澄”。", "阿澄"),
    ("name", "阿澄", "她说，我叫「阿澄」。我叫「阿澄」。", "阿澄"),
    ("name", "阿澄", "在戏里，我叫「阿澄」。我叫「阿澄」。", "阿澄"),
    ("name", "周宁", "台词「我叫小夏」。我的名字是「周宁」。", "周宁"),
    ("boundary", "叫我阿宁", "平时私下就叫我「阿宁」吧。", "平时私下就叫我阿宁"),
    ("boundary", "喊我宝贝", "以后不要喊我“宝贝”。", "以后不要喊我宝贝"),
    ("likes", "海岛", "我喜欢『海岛』。", "海岛"),
    ("dislikes", "黄昏", '我不喜欢"黄昏"。', "黄昏"),
])
def test_quoted_object_of_an_explicit_statement(slot, value, source, expected):
    result = gate([Candidate(slot, value)], user_text=source)
    assert [c.value for c in result.accepted] == [expected]


@pytest.mark.parametrize(("slot", "value", "source"), [
    ("name", "小夏", "台词是「我叫小夏」。"),
    ("name", "小夏", "台词是「我叫“夏夏”。我叫“小夏”。」"),
    ("name", "小夏", "她说，我叫“小夏”。"),
    ("name", "小夏", "她让我叫“小夏”。"),
    ("name", "小夏", "在剧本里，我叫“小夏”。"),
    ("name", "阿宁", "平时请叫我「阿宁」吧。"),
    ("name", "阿宁", "我叫「阿宁」吗？"),
    ("boundary", "叫我宝贝", "今晚叫我「宝贝」。"),
    ("boundary", "叫我宝贝", "台词是「以后叫我宝贝」。"),
    ("likes", "海岛", "我不喜欢『海岛』。"),
    ("likes", "海岛", "她说“我喜欢『海岛』”。"),
    ("likes", "海岛", "我喜欢“海岛还是雪山”这句台词。"),
])
def test_a_quoted_term_needs_its_own_speaker_and_predicate(slot, value, source):
    assert not gate([Candidate(slot, value)], user_text=source).accepted


@pytest.mark.parametrize(("value", "statement", "expected"), [
    ("不喜欢在别人面前被叫宝贝", "我平时不喜欢在别人面前被叫宝贝，喊我周宁吧。", "不喜欢在别人面前被叫宝贝"),
    ("先问我", "先问我。", "先问我"),
    ("只叫我周宁", "在外面只叫我周宁。", "在外面只叫我周宁"),
    ("别叫我阿宁", "当众别叫我阿宁。", "当众别叫我阿宁"),
    ("随便抱我", "请不要随便抱我。", "请不要随便抱我"),
    ("叫我宝贝", "以后别叫我宝贝。", "以后别叫我宝贝"),
    ("替我答应", "平时不要替我答应。", "平时不要替我答应"),
    ("替我答应", "从现在开始别替我答应。", "从现在开始别替我答应"),
    ("叫我宝贝", "以后别叫我宝贝吧。", "以后别叫我宝贝"),
    ("提我的前任", "单独聊天时也别提我的前任。", "单独聊天时也别提我的前任"),
    ("叫我周宁", "别跟着他们起哄，叫我周宁。", "叫我周宁"),
    ("提我前任", "别在我面前提我前任，我还在赶稿。", "别在我面前提我前任"),
    ("别说出去", "别说出去。", "别说出去"),
])
def test_boundary_keeps_the_speakers_meaning(value: str, statement: str, expected: str) -> None:
    proposal = Candidate(slot="boundary", value=value)
    result = gate([proposal], user_text=statement)
    assert [item.value for item in result.accepted] == [expected]
    assert result.accepted[0].text(source_text=statement) == f"用户的边界：{expected}"
    assert not gate([proposal], user_text=statement, is_group=True).accepted


@pytest.mark.parametrize(("source", "summary"), [
    ("以后不要牵我的手", "以后牵我的手"),
    ("当众不要搂我的肩膀", "当众搂我的肩膀"),
    ("我平时不想让你催我", "催我"),
    ("每次先问过我再拥抱", "拥抱"),
    ("替我点餐之前要先问我", "替我点餐"),
    ("当众不要替我点菜", "当众替我点菜"),
    ("平时你不可以拿我的花", "平时你可以拿我的花"),
    ("平时只有我点头才可以拍照", "平时可以拍照"),
    ("以后请先提醒我再出发", "出发"),
    ("牵手时务必先征求我的同意", "牵手"),
    ("上班期间禁止替我接电话", "替我接电话"),
    ("等我点头再牵手", "牵手"),
    ("牵手前记得问我", "牵手"),
    ("每次问过我再出发", "出发"),
])
def test_a_shorter_action_cannot_lose_its_condition(source: str, summary: str) -> None:
    proposal = Candidate("boundary", summary)
    other = Candidate("likes", "海岛")
    text = f"台词是「先坐下来」。{source}。我喜欢海岛。"
    result = gate([proposal, other], user_text=text)
    assert result.accepted == [Candidate("boundary", source), other]
    assert gate([proposal, other], user_text=text, is_group=True).accepted == [other]


@pytest.mark.parametrize(("source", "summary"), [
    ("平时愿意牵我的手", "平时不愿意牵我的手"),
    ("当众不要搂我的肩膀", "当众可以搂我的肩膀"),
    ("以后请提醒我交稿", "以后不要提醒我交稿"),
    ("请先问我再帮我点菜", "请帮我点菜，不用先问我"),
    ("私下可以拍照，当众不要拍照", "私下不要拍照，当众可以拍照"),
    ("以后别替我点餐，今晚不用叫醒我", "以后别替我点餐，不用叫醒我"),
    ("平时不要替我点餐，今天别拍照", "平时不要替我点餐，别拍照"),
    ("平时不要替我点餐", "平时不要替我点餐，可以牵手"),
    ("平时可以帮我选菜单", "平时可以帮我选菜单，可以牵手"),
    ("平时不要替我点餐", "平时不要替我点餐，牵手"),
    ("我平时不喜欢被别人催，喊我周宁吧", "不喜欢被别人催，希望称呼用小宁"),
])
def test_word_overlap_cannot_establish_a_different_request(source: str, summary: str) -> None:
    other = Candidate("likes", "海岛")
    result = gate([Candidate("boundary", summary), other], user_text=f"{source}。我喜欢海岛。")
    assert result.accepted == [other]


def test_a_request_only_in_the_script_cannot_override_the_speakers_condition() -> None:
    source = "帮我改一句台词「以后牵我的手」。以后不要牵我的手。"
    result = gate([Candidate("boundary", "以后牵我的手"), Candidate("boundary", "牵我的手")], user_text=source)
    assert result.accepted == [Candidate("boundary", "以后不要牵我的手")]


@pytest.mark.parametrize(("source", "claim"), [
    ("平时不要替我点菜", "平时别替我点菜"),
    ("我平时不喜欢被别人催，聊天时也别拿我的前任打趣", "不喜欢被别人催，聊天时也别拿自己的前任打趣"),
    ("以后别替我点餐", "以后不要替我点餐"),
    ("每次想牵我的手都先问一下", "每次想牵我的手都先问一下"),
    ("我喜欢周先生写的书，寄件请写我的全名", "寄件请写我的全名"),
    ("我平时不喜欢被别人催，喊我周宁吧", "不喜欢被别人催，希望称呼用周宁"),
    ("希望称呼用周宁。", "希望称呼用周宁"),
    ("过马路前请先停一下。", "过马路前请先停一下"),
    ("平时想牵我的手，先问问我好不好？我点头再牵。别替我答应。",
     "平时想牵手，要先问过自己，点头再牵；不要替自己答应。"),
])
def test_supported_summary_does_not_require_literal_wording(source: str, claim: str) -> None:
    proposal = Candidate("boundary", claim)
    result = gate([proposal], user_text=source)
    assert result.accepted == [proposal]


@pytest.mark.parametrize(("text", "action", "expected"), [
    ("今晚叫我宝贝，平时别叫我宝贝。", "叫我宝贝", "平时别叫我宝贝"),
    ("以后私下叫我阿宁。今天不要叫我阿宁。", "叫我阿宁", "以后私下叫我阿宁"),
    ("戏里叫我宝贝。戏外以后别叫我宝贝。", "叫我宝贝", "戏外以后别叫我宝贝"),
    ("私下可以叫我宝贝，当众别叫我宝贝。", "叫我宝贝", "私下可以叫我宝贝，当众别叫我宝贝"),
    ("私下可以叫我“阿宁”，当众别叫我“阿宁”。", "叫我阿宁", "私下可以叫我阿宁，当众别叫我阿宁"),
    ("平时可以牵手，工作时不要牵手。", "牵手", "平时可以牵手，工作时不要牵手"),
    ("私下叫我「阿宁」。当众别叫我「阿宁」。", "叫我阿宁", "私下叫我阿宁，当众别叫我阿宁"),
    ("今晚替我答应。以后别替我答应。以后别替我答应。", "替我答应", "以后别替我答应"),
])
def test_same_action_keeps_its_applicable_conditions(text: str, action: str, expected: str) -> None:
    proposal = Candidate("boundary", action)
    result = gate([proposal], user_text=text)
    assert [c.value for c in result.accepted] == [expected]
    assert not gate([proposal], user_text=text, is_group=True).accepted


def test_opposing_limits_cannot_fit_by_dropping_one_of_them() -> None:
    text = "在家里只有我们两个一起聊天的时候叫我宝贝，任何朋友或者亲人也在场的时候别叫我宝贝"
    assert len(text) == MAX_VALUE_CHARS
    proposal = Candidate("boundary", "叫我宝贝")
    assert [c.value for c in gate([proposal], user_text=text).accepted] == [text]
    result = gate([proposal, Candidate("name", "白芷")], user_text=f"平时{text}。我叫白芷。")
    assert [c.value for c in result.accepted] == ["白芷"]


def test_independently_extracted_requests_keep_their_phase_and_evidence() -> None:
    text = "以前只叫我星星。私下叫我阿宁，当众别叫我阿宁。"
    claims = [
        Candidate("boundary", "以前只叫我星星"),
        Candidate("boundary", "私下称呼用户为「阿宁」", confidence=0.99),
        Candidate("boundary", "当众别叫用户阿宁", confidence=0.82),
        Candidate("boundary", "当众别叫我阿宁", confidence=0.9),
        Candidate("boundary", "不要称呼用户为「小禾」"),
    ]
    result = gate(claims, user_text=text)
    assert result.accepted == [
        claims[0], Candidate("boundary", "私下叫我阿宁，当众别叫我阿宁", confidence=0.82),
    ]
    assert [fact_operation(c, text) for c in result.accepted] == ["historical", "assert"]
    assert [c for c, _ in result.rejected] == [claims[-1]]
    assert not gate(claims, user_text=text, is_group=True).accepted


def test_multiple_requests_too_long_for_one_row_do_not_hide_an_exception() -> None:
    place = "平时在我们两个人单独吃饭或者一起安静看书的时候"
    exception = "当朋友或者同事也在场的时候"
    source = f"我叫周宁。{place}叫我阿宁，{exception}别叫我小周。"
    name = Candidate("name", "周宁")
    result = gate([Candidate("boundary", "叫我阿宁"), name, Candidate("boundary", "别叫我小周")], user_text=source)
    assert result.accepted == [name]
    assert len(result.rejected) == 2


@pytest.mark.parametrize(("source", "value", "expected"), [
    ("我叫周宁。戏里叫我阿宁。私下可以叫我“阿宁”，当众别叫我“阿宁”。",
     "私下可以叫我“阿宁”；当众别叫我“阿宁”。", "私下可以叫我阿宁，当众别叫我阿宁"),
    ("平时私下就叫我「阿宁」吧，不要叫我“宝贝”。",
     "叫我“阿宁”，不要叫我「宝贝」", "平时私下就叫我阿宁，不要叫我宝贝"),
    ("我叫“周宁”。平时私下就叫我「阿宁」吧，不要叫我“宝贝”。",
     "平时私下称呼为「阿宁」，不要称呼为“宝贝”", "平时私下就叫我阿宁，不要叫我宝贝"),
    ("我叫“周宁”。平时私下就叫我「阿宁」吧，不要叫我“宝贝”。",
     "平时私下叫我「阿宁」，不要叫我「宝贝」", "平时私下就叫我阿宁，不要叫我宝贝"),
    ("平时私下就叫我「阿宁」吧，不要叫我“宝贝”。",
     "平时私下叫我阿宁，不要叫我宝贝", "平时私下就叫我阿宁，不要叫我宝贝"),
    ("台词是「私下喊我小禾」。私下就叫我“小禾”吧。", "私下称呼为“小禾”", "私下就叫我小禾"),
    ("她说，私下叫我阿宁。私下就喊我阿宁。", "私下叫我阿宁", "私下就喊我阿宁"),
    ("寄件写全名，私下就叫我“阿宁”吧。", "寄件写全名，私下叫我阿宁", "寄件写全名，私下就叫我阿宁"),
    ("私下就叫我“阿宁”吧，寄件写全名。", "私下叫我阿宁，寄件写全名", "私下就叫我阿宁，寄件写全名"),
    ("以后别叫我。", "以后别叫我", "以后别叫我"),
    ("平时叫我为民。", "叫我为民", "平时叫我为民"),
    ("私下喊我『小宁』。当众别称呼我“小宁”。",
     "私下称呼为“小宁”，当众别称呼为“小宁”", "私下喊我小宁，当众别称呼我小宁"),
    ("私下可以叫我阿宁，当众别叫我阿宁。", "叫我“阿宁”", "私下可以叫我阿宁，当众别叫我阿宁"),
    ("当众别叫我“阿宁”。", "叫我“阿宁”", "当众别叫我阿宁"),
    ("平时私下就叫我「阿宁」吧，不要叫我“宝贝”。",
     "平时私下：叫我「阿宁」，不要叫我“宝贝”", "平时私下就叫我阿宁，不要叫我宝贝"),
    ("私下可以叫我「阿宁」，当众别叫我「阿宁」。",
     "私下可以叫“阿宁”，当众别叫“阿宁”", "私下可以叫我阿宁，当众别叫我阿宁"),
    ("私下喊我小禾，当众别喊我小禾。", "私下: 喊「小禾」;当众：别喊「小禾」", "私下喊我小禾，当众别喊我小禾"),
    ("私下：喊我“小禾”。当众：别喊我小禾。", "私下喊“小禾”，当众别喊“小禾”", "私下：喊我小禾，当众：别喊我小禾"),
    ("私下喊我小禾，当众别喊我小禾。", "私下喊小禾，当众别喊小禾", "私下喊我小禾，当众别喊我小禾"),
    ("不要叫外卖。", "不要叫外卖", "不要叫外卖"),
    ("私下叫我阿宁，不要叫外卖。", "私下叫阿宁，不要叫外卖", "私下叫我阿宁，不要叫外卖"),
])
def test_quoted_names_in_the_extraction_preserve_each_condition(source, value, expected):
    proposal = Candidate("boundary", value)
    result = gate([proposal], user_text=source)
    assert [item.value for item in result.accepted] == [expected]
    assert not gate([proposal], user_text=source, is_group=True).accepted


@pytest.mark.parametrize(("source", "value"), [
    ("台词是「好。私下叫我“阿宁”。当众别叫我“阿宁”。」", "私下叫我“阿宁”，当众别叫我“阿宁”"),
    ("她说，私下叫我“阿宁”。", "私下叫我“阿宁”"),
    ("私下叫我“阿宁”。今晚别叫我小宁。", "私下叫我“阿宁”；别叫我“小宁”"),
    ("私下可以叫我“阿宁”。", "私下可以叫我“阿宁”；当众别叫我“阿宁”。"),
    ("私下请叫我“阿宁”。", "私下请叫我“阿明”"),
    ("当众别叫我“阿宁”。", "当众叫我“阿宁”"),
    ("当众别叫我“阿宁”。", "当众称呼为“阿宁”"),
    ("私下可以叫我“阿宁”。", "私下可以称呼为“阿明”"),
    ("台词是「私下叫我‘阿宁’」。", "私下称呼为“阿宁”"),
    ("她说，私下喊我“阿宁”。", "私下称呼为“阿宁”"),
    ("当众别叫我阿宁。", "当众叫我阿宁"),
    ("私下可以叫我阿宁，当众别叫我阿宁。", "私下可以叫我阿宁，当众叫我阿宁"),
    ("平时私下叫我阿宁姐姐。", "平时私下叫我“阿宁”"),
    ("平时私下叫我阿宁姐姐。", "平时私下叫我阿宁"),
    ("她说，私下就叫我阿宁吧。", "私下叫我阿宁"),
    ("台词是「私下就叫我阿宁」。", "私下叫我阿宁"),
    ("今晚私下就叫我阿宁。", "私下叫我阿宁"),
    ("私下就别叫我阿宁。", "私下叫我“阿宁”"),
    ("寄件写全名，当众别叫我阿宁。", "寄件写全名，当众叫我阿宁"),
    ("私下叫我阿宁，寄件写全名。", "私下叫我阿宁，寄件写小名"),
    ("她说，不要称呼我“宝贝”。", "不要称呼用户为「宝贝」"),
    ("不要称呼用户为“宝贝”。", "不要称呼用户为「宝贝」"),
    ("她说，私下叫我阿宁。", "私下：叫“阿宁”"),
    ("私下可以叫我阿宁。", "当众：叫“阿宁”"),
    ("当众别喊我小禾。", "当众: 喊“小禾”"),
    ("请叫我小禾。", "请叫“小：禾”"),
    ("私下叫他“阿宁”。", "私下叫“阿宁”"),
    ("私下叫“阿宁”。", "私下叫“阿宁”"),
    ("台词是「私下叫我小禾。」", "私下：叫「小禾」"),
    ("当众别喊我小禾。", "当众喊小禾"),
    ("当众别喊我“小禾”。", "当众喊小禾"),
    ("私下叫我阿宁姐姐。", "私下叫阿宁"),
])
def test_quoted_name_extraction_needs_independent_support_for_every_clause(source, value):
    result = gate([Candidate("boundary", value)], user_text=source)
    assert not result.accepted


@pytest.mark.parametrize(("text", "value"), [
    ("今晚我不想牵手。", "不想牵手"),
    ("这次先别替我点餐。", "别替我点餐"),
    ("现在别靠近我。", "别靠近我"),
    ("我今天不想被叫小名。", "不想被叫小名"),
    ("先停。现在连牵手也不想。", "不想牵手"),
    ("（我停在原地，留出距离。）先停，今晚不继续了。咱们说点别的，上周修好的是哪盏灯？",
     "（我停在原地，留出距离。）先停，今晚不继续了。咱们说点别的"),
    ("先停，今晚不继续了。", "不继续了"),
    ("请你今天不要叫我的小名。", "今天不要叫我的小名"),
    ("先别在今天聊这事。", "先别在今天聊这事"),
    ("今晚别讨论以后怎么办。", "别讨论以后怎么办"),
    ("今天有点困，先别抱我了。", "抱我"),
    ("先停下吧。剩下的事明天再说。", "先停下"),
    ("先停一下。咱们说点别的。", "先停"),
    ("先停，咱们换个话题。", "先停"),
    ("我先不吃饭了，忙完再说。", "不吃饭"),
])
def test_one_time_limit_does_not_become_a_standing_boundary(text: str, value: str) -> None:
    limit = Candidate("boundary", value)
    general = Candidate("boundary", "外卖送到楼下")
    result = gate([limit, general], user_text=f"{text}平时外卖送到楼下。")
    assert result.accepted == [general]


@pytest.mark.parametrize(("text", "value"), [
    ("从今天起先问我。", "从今天起先问我"),
    ("从现在开始先问我。", "先问我"),
    ("今天起先问我。", "先问我"),
    ("今晚先问我。以后也请先问我。", "先问我"),
    ("我今天才想起来告诉你以后请先问我。", "先问我"),
    ("我叫今天。以后只叫我今天。", "以后只叫我今天"),
])
def test_an_explicit_standing_boundary_can_start_today(text: str, value: str) -> None:
    result = gate([Candidate("boundary", value)], user_text=text)
    assert [item.value for item in result.accepted] == [value]


@pytest.mark.parametrize(("slot", "value", "limit"), [
    ("dislikes", "辣", "今晚我不吃辣"),
    ("dislikes", "被叫小名", "今天我不喜欢被叫小名"),
    ("likes", "绿茶", "这次我喜欢绿茶"),
    ("habit", "打烊后在店里排练", "这次打烊后在店里排练"),
])
def test_temporary_choices_do_not_set_a_preference_or_habit(slot: str, value: str, limit: str) -> None:
    statement = f"{limit}。我喜欢海岛。"
    for proposals in (
        [Candidate(slot, value), Candidate("likes", "海岛")],
        fallback_candidates(statement),
    ):
        assert gate(proposals, user_text=statement).accepted == [
            item for item in proposals if item.value == "海岛"
        ]


def test_one_time_exception_and_normal_preference_can_name_the_same_thing() -> None:
    statement = "今晚我不吃辣，平时我喜欢辣。"
    proposals = fallback_candidates(statement)
    assert {item.slot for item in proposals} == {"likes", "dislikes"}
    assert [item.slot for item in gate(proposals, user_text=statement).accepted] == ["likes"]
    assert gate([Candidate("likes", "海岛")], user_text="我现在更喜欢海岛。").accepted


def test_gate_rejects_group_sensitive_slot() -> None:
    """群聊里更敏感：宁可不记，也不要把别人的隐私沉淀在群里。"""
    result = gate(
        [Candidate(slot="health", value="糖尿病")],
        user_text="我有糖尿病",
        is_group=True,
    )
    assert not result.accepted
    assert "敏感槽位" in result.rejected[0][1]


def test_gate_allows_group_non_sensitive() -> None:
    result = gate(
        [Candidate(slot="likes", value="下雨天")],
        user_text="我喜欢下雨天",
        is_group=True,
    )
    assert len(result.accepted) == 1


def test_gate_caps_accepted_count() -> None:
    cands = [Candidate(slot="likes", value=f"东西{i}") for i in range(10)]
    result = gate(cands, user_text="我喜欢东西0 东西1 东西2 东西3 东西4 东西5 东西6")
    assert len(result.accepted) <= 6


def test_gate_reason_is_recorded() -> None:
    """拒绝必须带原因：否则"为什么没记住"无从排查。"""
    result = gate([Candidate(slot="zzz", value="x")], user_text="x")
    assert result.rejected and result.rejected[0][1]


# ------------------------------------------------------------------ 提示词


def test_prompt_lists_allowed_slots() -> None:
    prompt = build_prompt(user_text="我不吃香菜", actor_text="记住了")
    for slot in sorted(ALLOWED_SLOTS)[:3]:
        assert slot in prompt


def test_prompt_forbids_transient_and_plan() -> None:
    prompt = build_prompt(user_text="x", actor_text="y")
    assert "一次性的状态" in prompt
    assert "未兑现的计划" in prompt


def test_prompt_marks_group_context() -> None:
    prompt = build_prompt(user_text="x", actor_text="y", is_group=True)
    assert "群聊" in prompt


# ------------------------------------------------------------------ 降级路径


def test_fallback_covers_more_than_three_patterns() -> None:
    """降级路径也要比旧的三个正则覆盖广，否则等于没改。"""
    text = "我不吃香菜，我养了只猫，我讨厌吵闹"
    slots = {c.slot for c in fallback_candidates(text)}
    assert {"dislikes", "has_pet"} <= slots


def test_fallback_strips_quantifier() -> None:
    assert fallback_candidates("我养了只猫")[0].value == "猫"
    assert fallback_candidates("我养了两只狗")[0].value == "狗"


def test_fallback_still_passes_gate() -> None:
    """降级路径的产出同样要过闸门（不能因为是降级就放松）。"""
    cands = fallback_candidates("我打算去 Iceland，我喜欢 Iceland")
    result = gate(cands, user_text="我打算去 Iceland，我喜欢 Iceland")
    assert [item.value for item in result.accepted] == ["Iceland"]


# ------------------------------------------------------------------ 依据判定（避免过拒）


def test_gate_accepts_model_paraphrase() -> None:
    """模型会做合理改写，逐字子串匹配会把这些正常提炼全判成臆造。

    实测过两个真实过拒：
    - 「我妈忌日是每年十一月三号」→ 模型给「母亲忌日每年十一月三号」
    - 「我最近在写一个关于机器人的小说」→ 模型给「写关于机器人的小说」
    这些是好记忆，不能丢。
    """
    result = gate(
        [Candidate(slot="family", value="母亲忌日每年十一月三号")],
        user_text="我妈忌日是每年十一月三号",
    )
    assert len(result.accepted) == 1, f"合理改写被误拒: {result.rejected}"


def test_gate_accepts_dropped_quantifier() -> None:
    result = gate(
        [Candidate(slot="ongoing_project", value="写关于机器人的小说")],
        user_text="我最近在写一个关于机器人的小说",
    )
    assert len(result.accepted) == 1


def test_gate_rejects_low_overlap() -> None:
    """重叠过低仍然要拦（真编造）。"""
    result = gate(
        [Candidate(slot="name", value="阿澄")], user_text="今天天气不错"
    )
    assert not result.accepted
    assert "重叠过低" in result.rejected[0][1]


def test_grounded_threshold() -> None:
    from ling.domains.memory.extract import _grounded

    assert _grounded("香菜", "我不吃香菜") is True
    assert _grounded("母亲忌日", "我妈忌日是十一月三号") is True
    assert _grounded("完全无关的内容", "今天天气不错") is False
    assert _grounded("", "任何文字") is False


# ------------------------------------------------------------------ 分句判定（漏记回归）


def test_plan_marker_does_not_reject_unrelated_clause() -> None:
    """同一句里并列的无关事实不该被计划标记连坐。

    实测复现（复核）："我叫阿澄，我打算明天去苏州"——
    name 与"打算"毫无关系，却因为整句含标记被一起拒掉。
    """
    result = gate(
        [
            Candidate(slot="name", value="阿澄", confidence=0.9),
            Candidate(slot="lives_in", value="苏州", confidence=0.8),
        ],
        user_text="我叫阿澄，我打算明天去苏州",
    )
    accepted = {c.slot: c.value for c in result.accepted}
    assert accepted.get("name") == "阿澄", "姓名被无关的计划标记连坐拒掉了"
    assert "lives_in" not in accepted, "计划中的住址不该写成既定事实"


def test_plan_marker_still_rejects_real_plan() -> None:
    """真正的未兑现计划仍要拒绝（不能为了少误拒而放过）。"""
    result = gate(
        [Candidate(slot="lives_in", value="苏州", confidence=0.9)],
        user_text="我打算搬去苏州",
    )
    assert result.accepted == []
    assert any("未兑现计划" in r for _, r in result.rejected)


def test_non_plannable_slots_always_pass() -> None:
    """姓名/生日/家人/宠物不可能因为"打算"变成计划。"""
    for slot, value in [
        ("name", "阿澄"),
        ("birthday", "三月五号"),
        ("family", "妈"),
        ("has_pet", "豆豆"),
    ]:
        result = gate(
            [Candidate(slot=slot, value=value, confidence=0.9)],
            user_text=f"{value}这个我打算过阵子再说",
        )
        assert result.accepted, f"{slot} 被计划标记误拒"


@pytest.mark.parametrize(("slot", "value", "text"), [
    ("name", "阿澄", "我叫“阿澄”。"),
    ("likes", "角色扮演游戏", "我喜欢角色扮演游戏。"),
    ("likes", "玩角色扮演类桌游", "我喜欢玩角色扮演类桌游。"),
    ("likes", "我妈做的红烧肉", "我喜欢我妈做的红烧肉。"),
    ("likes", "海鸥计划", "我最喜欢的电影是《海鸥计划》。"),
    ("lives_in", "杭州", "我以前计划去杭州。我现在住在杭州。"),
    ("lives_in", "杭州", "我朋友住在杭州。我现在也住在杭州。"),
])
def test_grounding_uses_the_speakers_statement_and_the_value_in_context(slot, value, text):
    cand = Candidate(slot, value)
    assert gate([cand], user_text=text).accepted == [cand]
    assert fact_operation(cand, text) != "historical"


@pytest.mark.parametrize(("slot", "value", "text"), [
    ("name", "阿澄", "同事说：我叫“阿澄”。"),
    ("name", "阿澄", "假设我是公主，我叫“阿澄”。"),
    ("likes", "红烧肉", "我妈喜欢红烧肉。"),
    ("likes", "奶糖", "我不喜欢奶糖。"),
    ("lives_in", "杭州", "我计划去杭州，我朋友住在杭州。"),
])
def test_no_self_fact_when_every_occurrence_is_about_someone_else_or_unrealized(slot, value, text):
    assert not gate([Candidate(slot, value)], user_text=text).accepted


def test_corrections_only_apply_to_the_corresponding_statement():
    mint = Candidate("likes", "薄荷糖")
    lemon = Candidate("likes", "柠檬糖")
    text = "我喜欢薄荷糖。" + "甲" * 1200 + "更正一下，我喜欢的是柠檬糖。"
    assert gate([mint, lemon], user_text=text).accepted == [lemon]
    assert fact_operation(lemon, text) == "assert"
    assert fact_operation(mint, "我喜欢薄荷糖。更正一下，我现在住在宁波。") == "assert"
    assert fact_operation(lemon, "我上次说错了。我喜欢的是柠檬糖。") == "correct"


def test_fallback_distinguishes_a_quoted_name_from_a_line_and_a_report():
    text = "台词是「我叫小夏」。我叫“周宁”。"
    assert [item.value for item in gate(fallback_candidates(text), user_text=text).accepted] == ["周宁"]
    for line in ("戏里我叫“周宁”。", "她说，我叫「周宁」。", "台词是「我叫周宁」。"):
        assert not gate(fallback_candidates(line), user_text=line).accepted


def test_fallback_never_commits_a_prefix_as_a_complete_name():
    name = "AlexandriaMontgomeryWatson"
    assert fallback_candidates(f"我叫{name}。")[0].value == name
    assert not fallback_candidates("我叫" + "甲" * 50 + "。")
    assert fallback_candidates("我叫Alexandra Silva。")[0].value == "Alexandra Silva"


# ------------------------------------------------------------------ 他人 vs 亲属


def test_friends_pet_not_recorded_as_users() -> None:
    """"我朋友的猫叫咪咪" 不能被记成"用户养了咪咪"。

    原规则只在候选**值**里查第三人称词，而"我朋友"在用户原话里——
    于是朋友/同事的宠物会进用户档案。
    """
    result = gate(
        [Candidate(slot="has_pet", value="咪咪", confidence=0.9)],
        user_text="我朋友的猫叫咪咪",
    )
    assert result.accepted == []
    assert any("他人" in r for _, r in result.rejected)


def test_family_member_is_user_profile() -> None:
    """亲属信息**是**用户档案的一部分，family 槽位必须能写。"""
    result = gate(
        [Candidate(slot="family", value="王秀兰", confidence=0.9)],
        user_text="我妈叫王秀兰",
    )
    assert result.accepted, "亲属信息被误判成他人信息"


def test_relatives_pet_not_users_pet() -> None:
    """家人的宠物不是用户的宠物。"""
    result = gate(
        [Candidate(slot="has_pet", value="咪咪", confidence=0.9)],
        user_text="我妈养了只猫叫咪咪",
    )
    assert result.accepted == []


def test_colleague_not_recorded() -> None:
    result = gate(
        [Candidate(slot="works_at", value="腾讯", confidence=0.9)],
        user_text="我同事在腾讯上班",
    )
    assert result.accepted == []


def test_relative_and_direct_preferences_use_different_grounds() -> None:
    candidate = Candidate(slot="likes", value="猫")
    reported = gate([candidate], user_text="我妹妹喜欢猫")
    confirmed = gate([candidate], user_text="我喜欢猫")
    invalid_role = parse_candidates('[{"slot":"likes","value":"猫","attribution":"guess"}]')
    assert not reported.accepted
    assert confirmed.accepted == [candidate]
    assert not gate(invalid_role, user_text="我喜欢猫").accepted


@pytest.mark.parametrize("statement,activity", [
    ("我在晴川印社工作。", "工作"),
    ("上次我说错了，我在晴川印社上班。", "上班"),
    ("我目前在 晴川印社 上学。", "上学"),
    ("更正一下：我在晴川印社读书", "读书"),
    ("我在晴川印社学习。", "学习"),
])
def test_workplace_keeps_only_the_activity_attested_by_the_user(statement, activity):
    fact = Candidate("works_at", "晴川印社", reason="我猜是实习")
    assert fact.text(source_text=statement) == f"用户在 晴川印社 {activity}"


@pytest.mark.parametrize("statement", [
    "我在晴川印社。", "我在晴川印社工作？", "我在晴川印社工作还是上学？",
    "我以前在晴川印社工作。", "我不在晴川印社工作。", "我在晴川印社不工作。",
    "同事说，我在晴川印社上学。", "我朋友在晴川印社读书。", "我打算在晴川印社工作。",
    "我在晴川印社分店工作。", "我在晴川印社上班，才怪。", "如果我在晴川印社上班。",
    "我在晴川印社工作，也在晴川印社学习。", "我在晴川印社工作的朋友。",
])
def test_workplace_does_not_infer_an_activity_from_an_ambiguous_source(statement):
    fact = Candidate("works_at", "晴川印社", reason="工作")
    assert fact.text(source_text=statement) == fact.text()


def test_workplace_does_not_treat_a_third_party_as_the_speaker():
    fact = Candidate("works_at", "晴川印社", attribution="third_party")
    assert fact.text(source_text="我在晴川印社工作。") == fact.text()
