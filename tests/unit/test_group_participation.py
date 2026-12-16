"""Check the offered wire protocol independently of any particular persona."""

import pytest

from ling.capabilities.action_menu import ActionMenu, Candidate
from ling.capabilities.tag_specs import TurnEnvironment
from ling.kernel.autonomy import AutonomyTurnService, GroupTargetSignals, ModelStatus
from ling.kernel.decision import DecisionContext
from ling.models.router import StreamOutcome
from ling.ports.config import EffectiveConfig
from ling.ports.model import ModelChunk
from ling.settings.window_policy import FixedConfigReader


def menu(*, required=False, note=True):
    offered = ActionMenu.build(
        TurnEnvironment(channel="onebot", is_group=True), sender=None, voice=False, can_react=False,
        delay=False, silence=not required, group=True, can_note=note,
    )
    offered.issue([])
    return offered


@pytest.mark.parametrize("action,expected", [
    ("旁听", "listen"), ("沉默", "listen"), ("等待", "wait"), ("离开", "leave"),
])
def test_group_actions_and_notes_remain_out_of_text(action, expected):
    offered = menu()
    example = f"<<动作 {offered.code} {action}>>"
    assert example in offered.prompt and "沉默单独一行" not in offered.prompt
    assert offered.parse(example).participation == expected
    assert offered.parse(example + "\n加一句").rejected
    required = menu(required=True)
    assert action not in required.prompt
    assert required.parse(f"<<动作 {required.code} {action}>>").rejected
    raw = f"<<动作 {offered.code} {action} | 打算 话题 等他们说完再问>>"
    for pos in range(len(raw) + 1):
        candidate = Candidate(offered)
        assert not candidate.feed(raw[:pos]) and not candidate.feed(raw[pos:])
        result = candidate.finish()
        assert not result.rejected and result.first("沉默") and result.participation == expected
        assert result.intention == {"operation": "replace", "scope": "topic", "note": "等他们说完再问"}
        assert not result.body


def test_group_silence_requires_the_current_menu_and_a_complete_control_line():
    offered = menu(note=False)
    old = f"<<动作 {offered.code} 沉默>>"
    assert old in offered.prompt
    offered.issue([])
    assert old not in offered.prompt and offered.parse(old).rejected
    for text in ("沉默", "那本书叫《沉默》。"):
        candidate = Candidate(offered)
        for char in text:
            assert not candidate.feed(char)
        result = candidate.finish()
        assert result.body == text and not result.actions and not result.rejected


def test_malformed_optional_note_keeps_answer_but_mixed_action_rejected():
    offered = menu()
    line = f"<<动作 {offered.code} 打算 错误范围 提醒>>"
    answer = offered.parse(line + "\n这台我也有。")
    assert not answer.rejected and answer.body == "这台我也有。" and answer.intention is None
    assert offered.parse(f"<<动作 {offered.code} 离开 | 放下打算>>\n不能混入正文").rejected
    assert offered.parse(f"<<动作 {offered.code} 打算 本次 保持关注>>\n正文").intention["scope"] == "window"
    candidate = Candidate(offered)
    assert not candidate.feed("正文\n" + line)
    assert candidate.finish().rejected
    restricted = menu(required=True)
    assert restricted.parse(f"<<动作 {restricted.code} 沉默>>").rejected
    assert not restricted.parse(f"<<动作 {restricted.code} 放下打算>>\n正文").rejected
    unavailable = menu(note=False)
    assert unavailable.parse(f"<<动作 {unavailable.code} 旁听 | 放下打算>>").rejected
    assert not unavailable.parse(f"<<动作 {unavailable.code} 旁听>>").rejected


@pytest.mark.parametrize("debug", [False, True])
@pytest.mark.parametrize("participate", [False, True])
async def test_other_addressee_can_inform_but_not_force_a_decision(debug, participate):
    seen = []

    class Model:
        async def stream(self, config, *, messages, **kwargs):
            seen.append(messages[-1].content)
            yield ModelChunk(delta='{"respond":' + ("true" if participate else "false") + "}"), StreamOutcome()

    choice = await AutonomyTurnService(
        router=Model(), config_reader=FixedConfigReader(EffectiveConfig(revision=1)),
    ).choose(DecisionContext(is_group=True), text="小明，你怎么看？", direct_inbound_debug=debug,
             group_target_signals=GroupTargetSignals(is_reply_to_other=True))
    assert choice.respond is participate and choice.model_status == ModelStatus.ok
    assert "其他对象" in seen[0]


@pytest.mark.parametrize("header", ["<<动作\t", "<<动作　", "＜＜动作 ", "<< 动作 "])
@pytest.mark.parametrize("location", ["first", "later", "literal"])
def test_ambiguous_action_cannot_leak_a_private_note(header, location):
    offered = menu()
    line = f"{header}{offered.code} 打算 话题 等他们说完>>"
    marker = f"<<动作 {offered.code} 原文>>"
    raw = {"first": line + "\n好的", "later": "好的\n" + line, "literal": marker + "\n" + line}[location]
    candidate = Candidate(offered)
    for token in raw:
        assert candidate.feed(token) == ""
    result = candidate.finish()
    assert result.rejected and not result.body
    assert offered.parse("动作轻一点。").body == "动作轻一点。"


@pytest.mark.parametrize("output,valid", [
    ('{"respond":false,"action":"listen","respond":true,"action":"speak"}', False),
    ('{"respond":true,"action":"listen","action":"speak"}', False),
    ('{"respond":true,"focus":2,"focus":1}', False),
    ('{"respond":true,"action":"speak","intention":{"operation":"clear","operation":"replace"}}', True),
    ('{"respond":true,"intention":{},"intention":{"operation":"clear"}}', True),
])
async def test_group_choice_rejects_ambiguous_decision_but_isolates_an_invalid_note(output, valid):
    from ling.kernel.group_participation import choice_fields

    class Model:
        async def stream(self, *args, **kwargs):
            yield ModelChunk(delta=output), StreamOutcome()

    choice = await AutonomyTurnService(
        router=Model(), config_reader=FixedConfigReader(EffectiveConfig(revision=1)),
    ).choose(DecisionContext(is_group=True), text="说点啥？", group_candidates=2)
    assert choice.model_status == (ModelStatus.ok if valid else ModelStatus.error)
    assert choice.respond is valid
    assert not choice_fields(output).get("intention")
