"""「回不回」的自主选择：Web 与 QQ 共用同一个选择器。

这一层存在的理由：在这之前"回不回"不是决定，而是**规则的结果**——
私聊有文本必回、群聊被点名必回、普通群聊必沉默。模型从未参与过：
Web 路径想调模型但它读 `app.state.config_service`（**该属性不存在**），
永远静默退回规则；QQ 路径连模型都不问。

本文件钉三件事：

1. **模型真的被调用**（这是给那个死代码 bug 收尸的断言）
2. 模型不可用时私聊保留基线，群聊不发言，均如实标记失败状态
3. L0 硬约束（防刷屏上限）模型无权推翻
"""

from __future__ import annotations

from collections.abc import AsyncIterator

import pytest

from ling.kernel.autonomy import AutonomyTurnService, ModelStatus, Situation
from ling.kernel.decision import DecisionContext
from ling.ports.model import ModelChunk, ModelError, ModelErrorKind
from tests.integration.conftest import TestEnv

pytestmark = pytest.mark.w0_web


class _Config:
    def __init__(self, **dialogue: object) -> None:
        self._dialogue = dialogue
        self.calls = 0

    async def effective(self):  # noqa: ANN202
        from types import SimpleNamespace

        self.calls += 1
        base = {
            "private_may_stay_silent": True,
            "group_mention_requires_reply": True,
        }
        base.update(self._dialogue)
        return SimpleNamespace(dialogue=SimpleNamespace(**base))


class _Router:
    def __init__(
        self, *, reply: str = '{"respond": true, "reason": "想回", "length": "normal"}',
        error: ModelError | None = None,
    ) -> None:
        self._reply = reply
        self._error = error
        self.calls: list[dict] = []

    async def stream(self, effective, *, profile, messages, **kw) -> AsyncIterator:  # noqa: ANN001, ANN003
        from ling.models.router import StreamOutcome

        self.calls.append({"profile": profile, "messages": messages})
        if self._error is not None:
            raise self._error
        if self._reply:
            yield ModelChunk(delta=self._reply), StreamOutcome()
        yield ModelChunk(done=True), StreamOutcome(text=self._reply)


def _private() -> DecisionContext:
    return DecisionContext(
        is_group=False, mentioned=False, addressed_to_actor=True, has_meaningful_text=True
    )


def _group(*, mentioned: bool = False, recent: int = 0, budget: int = 3) -> DecisionContext:
    return DecisionContext(
        is_group=True,
        mentioned=mentioned,
        addressed_to_actor=mentioned,
        is_question=False,
        recent_actor_turns=recent,
        group_turn_budget=budget,
        has_meaningful_text=True,
    )


# ---------------------------------------------------------------- 模型真的被调用


async def test_private_calls_model_by_default(logged_in: TestEnv) -> None:  # noqa: ARG001
    """私聊默认会问模型——这是"人不是句句有回应"的开关。

    断言 `calls` 非空是关键：只断言"返回了 reply"抓不住"模型从未被调用"
    这个 bug（上一版就是这样活了很久）。
    """
    cfg, router = _Config(), _Router(reply='{"respond": true, "reason": "接话", "length": "brief"}')
    choice = await AutonomyTurnService(router=router, config_reader=cfg).choose(
        _private(), text="你好"
    )
    assert cfg.calls >= 1, "根本没有读配置"
    assert router.calls, "模型没有被调用"
    assert choice.respond is True
    assert choice.length == "brief"
    assert choice.model_status is ModelStatus.ok


async def test_private_can_stay_silent(logged_in: TestEnv) -> None:  # noqa: ARG001
    """模型说不回，就真的不回——私聊也一样。"""
    router = _Router(reply='{"respond": false, "reason": "不想接", "length": "normal"}')
    choice = await AutonomyTurnService(router=router, config_reader=_Config()).choose(
        _private(), text="你好"
    )
    assert choice.respond is False
    assert choice.model_status is ModelStatus.ok
    assert choice.baseline == "reply", "基线本来是必回，模型改变了结论"


@pytest.mark.parametrize("legacy", [False, True])
async def test_private_preference_does_not_force_response(legacy: bool) -> None:
    router = _Router(reply='{"respond": false, "reason": "不想接"}')
    cfg = _Config(private_may_stay_silent=legacy, private_reply_preference="有空时再聊编织")
    choice = await AutonomyTurnService(router=router, config_reader=cfg).choose(_private(), text="你好")
    assert not choice.respond and choice.model_status is ModelStatus.ok
    text = str(router.calls[0]["messages"])
    assert ("尽量得到回应" in text) is (not legacy)
    assert "有空时再聊编织" in text
    await AutonomyTurnService(router=router, config_reader=cfg).choose(_group(mentioned=True), text="你好")
    assert "有空时再聊编织" not in str(router.calls[1]["messages"])


@pytest.mark.parametrize("legacy", [False, True])
@pytest.mark.parametrize("respond", [False, True])
async def test_group_mention_allows_either_choice_even_with_legacy_settings(legacy: bool, respond: bool) -> None:
    router = _Router(reply='{"respond": ' + str(respond).lower() + ', "reason": "看过了"}')
    choice = await AutonomyTurnService(
        router=router, config_reader=_Config(group_mention_requires_reply=legacy)
    ).choose(_group(mentioned=True), text="@ling 在吗")
    assert choice.respond is respond
    assert choice.model_status is ModelStatus.ok
    assert [call["profile"] for call in router.calls] == ["dialogue.group"]


# ---------------------------------------------------------------- 退回与状态


@pytest.mark.parametrize("status", [ModelStatus.unbound, ModelStatus.error])
async def test_failed_group_mention_never_suggests_sending(status: ModelStatus) -> None:
    router = None if status is ModelStatus.unbound else _Router(reply="无法判断")
    choice = await AutonomyTurnService(router=router, config_reader=_Config()).choose(
        _group(mentioned=True), text="@ling 在吗"
    )
    assert choice.model_status is status
    assert not choice.respond and not choice.model_participated
    assert not choice.skip_code and choice.silent_ack is None


async def test_unbound_role_falls_back_and_says_so(logged_in: TestEnv) -> None:  # noqa: ARG001
    """职责没绑定时退回基线，**但状态如实标记**。

    不能因为"有回退很安全"就把 unbound 显示成 ok——那正是上一版 bug 的成因：
    外面看起来一切正常，实际模型从未参与。
    """
    router = _Router(
        error=ModelError(ModelErrorKind.unsupported, "职责 dialogue.fast 尚未绑定模型")
    )
    choice = await AutonomyTurnService(router=router, config_reader=_Config()).choose(
        _private(), text="你好"
    )
    assert choice.respond and choice.choose_in_reply and "必须回应" not in choice.reason
    assert choice.model_status is ModelStatus.unbound
    assert choice.model_participated is False


@pytest.mark.parametrize("finish", [None, "length", "content_filter", "stop", "duplicate_key"])
async def test_only_a_finished_unambiguous_choice_is_silence(logged_in: TestEnv, finish) -> None:  # noqa: ARG001
    from ling.models.router import StreamOutcome

    class Interrupted(_Router):
        async def stream(self, *args, **kwargs):
            answer = '{"respond":true,"respond":false}' if finish == "duplicate_key" else '{"respond":false}'
            yield ModelChunk(delta=answer), StreamOutcome()
            if finish:
                reason = "stop" if finish == "duplicate_key" else finish
                yield ModelChunk(done=True, finish_reason=reason), StreamOutcome(text=answer)

    result = await AutonomyTurnService(router=Interrupted(), config_reader=_Config()).choose(_private(), text="你好")
    assert result.model_status is (ModelStatus.ok if finish == "stop" else ModelStatus.error)
    assert result.respond is (finish != "stop")
    assert result.choose_in_reply is (finish != "stop")


async def test_garbage_output_falls_back(logged_in: TestEnv) -> None:  # noqa: ARG001
    router = _Router(reply="我觉得应该回一下吧")
    choice = await AutonomyTurnService(router=router, config_reader=_Config()).choose(
        _private(), text="你好"
    )
    assert choice.respond and choice.choose_in_reply
    assert choice.model_status is ModelStatus.error


async def test_missing_router_marks_unbound(logged_in: TestEnv) -> None:  # noqa: ARG001
    choice = await AutonomyTurnService(router=None, config_reader=_Config()).choose(
        _private(), text="你好"
    )
    assert choice.model_status is ModelStatus.unbound
    assert choice.respond is True


@pytest.mark.parametrize("raw", [
    '{"respond":false}\n{"respond":tr',
    '[{"respond":false},',
    '```json\n{"respond":false}\n```\n{"respond":true}',
    '```json\n{"respond":false}',
    '说明 {"respond":false}',
])
@pytest.mark.parametrize("group", [True, False])
async def test_choice_requires_one_complete_document(raw, group):
    ctx = DecisionContext(is_group=True) if group else _private()
    choice = await AutonomyTurnService(router=_Router(reply=raw), config_reader=_Config()).choose(
        ctx, text="你好", group_candidates=1 if group else 0,
    )
    assert choice.model_status is ModelStatus.error


async def test_json_wrapped_in_code_fence_is_accepted(logged_in: TestEnv) -> None:  # noqa: ARG001
    """模型常把 JSON 包在 ``` 里。剥掉即可，但不要"猜"别的格式。"""
    router = _Router(
        reply='```json\n{"respond": false, "reason": "不相关", "length": "brief"}\n```'
    )
    choice = await AutonomyTurnService(router=router, config_reader=_Config()).choose(
        _private(), text="你好"
    )
    assert choice.respond is False
    assert choice.model_status is ModelStatus.ok


# ---------------------------------------------------------------- L0 硬约束


async def test_frequency_cap_is_never_overridden(logged_in: TestEnv) -> None:  # noqa: ARG001
    """防刷屏上限是 L0。模型说"要回"也没用。

    "再像人也不能刷屏"——这条不能因为要显得自主就放开。
    """
    router = _Router(reply='{"respond": true, "reason": "想说话"}')
    choice = await AutonomyTurnService(router=router, config_reader=_Config()).choose(
        _group(recent=3, budget=3), text="随便聊聊"
    )
    assert choice.respond is False
    assert choice.model_status is ModelStatus.not_asked
    assert router.calls == [], "被 L0 挡住时不该浪费一次模型调用"
    assert "上限" in choice.reason


async def test_plain_group_message_asks_model(logged_in: TestEnv) -> None:  # noqa: ARG001
    """群里没点名 → 弹性区间 → 模型参与（这条路径以前在 QQ 上根本不存在）。"""
    router = _Router(reply='{"respond": true, "reason": "这个话题我懂"}')
    choice = await AutonomyTurnService(router=router, config_reader=_Config()).choose(
        _group(), text="今天好热"
    )
    assert router.calls, "群聊弹性区间没有问模型"
    assert choice.respond is True
    assert choice.model_status is ModelStatus.ok


# ---------------------------------------------------------------- 处境：在休息


def _situation_with_affect(text: str):  # noqa: ANN202
    async def _read() -> Situation:
        return Situation(availability="low", affect_text=text)

    return _read


def _persona_with_traits(text: str, traits: dict):  # noqa: ANN202
    """模拟 make_persona_reader：system_prompt + traits。"""
    from ling.domains.persona.service import format_traits

    async def _read() -> str:
        parts = [text] if text else []
        rendered = format_traits(traits)
        if rendered:
            parts.append(rendered)
        return "\n".join(parts)

    return _read


def _persona(text: str):  # noqa: ANN202
    async def _read() -> str:
        return text

    return _read


def _group_ctx() -> DecisionContext:
    return DecisionContext(
        is_group=True,
        mentioned=False,
        addressed_to_actor=False,
        is_question=False,
        recent_actor_turns=0,
        has_meaningful_text=True,
        group_turn_budget=3,
    )


def _situation(availability: str = "available", load_text: str = "", band: str = "low"):  # noqa: ANN202
    async def _read() -> Situation:
        return Situation(availability=availability, load_band=band, load_text=load_text)

    return _read


@pytest.mark.parametrize("respond", [False, True])
async def test_low_energy_leaves_both_choices_open(respond: bool) -> None:
    router = _Router(reply='{"respond": ' + str(respond).lower() + ', "reason": "听到了"}')
    choice = await AutonomyTurnService(
        router=router, config_reader=_Config(), situation_reader=_situation("resting")
    ).choose(_private(), text="在吗")
    assert choice.respond is respond and choice.model_status is ModelStatus.ok
    assert "精力较低" in str(router.calls[0]["messages"])
    assert choice.availability == "resting"


async def test_resting_skip_can_be_turned_off(logged_in: TestEnv) -> None:  # noqa: ARG001
    """关掉开关就交回模型判断——有人希望她休息也回。"""
    router = _Router(reply='{"respond": true, "reason": "想聊", "length": "normal"}')
    choice = await AutonomyTurnService(
        router=router,
        config_reader=_Config(rest_may_skip=False),
        situation_reader=_situation("resting"),
    ).choose(_private(), text="在吗")
    assert router.calls, "开关关着却仍然没问模型"
    assert choice.respond is True


async def test_urgent_is_never_eaten_by_rest(logged_in: TestEnv) -> None:  # noqa: ARG001
    """紧急求助不能被"在休息"吃掉。

    这不是语气问题，是**功能失败**：把一条求救默默吞掉，和"语气不好"
    不是一个量级。所以宁可误判为紧急，也不要漏掉。
    """
    for text in ("救命", "出事了帮我", "快回我一下", "urgent"):
        router = _Router()
        choice = await AutonomyTurnService(
            router=router,
            config_reader=_Config(),
            situation_reader=_situation("resting"),
        ).choose(_private(), text=text)
        assert router.calls, f"紧急内容「{text}」被休息门吞掉了"
        assert choice.model_status is ModelStatus.ok


async def test_situation_reaches_the_prompt(logged_in: TestEnv) -> None:  # noqa: ARG001
    """处境要进 prompt——只陈述状态，**不规定语气**。

    用户要求行为风格由人设决定，所以这里只给"我此刻：当前可用于交流的精力有限"这类事实，
    怎么写由模型和人设决定。
    """
    router = _Router(reply='{"respond": true, "reason": "ok"}')
    await AutonomyTurnService(
        router=router,
        config_reader=_Config(),
        situation_reader=_situation("low", load_text="这段对话目前有一定交流负担", band="medium"),
    ).choose(_private(), text="聊聊天")
    assert router.calls
    prompt = router.calls[0]["messages"][1].content
    assert "当前可用于交流的精力有限" in prompt
    assert "有一定交流负担" in prompt and "有点累" not in prompt
    for forbidden in ("冷淡", "生气", "你应该"):
        assert forbidden not in prompt, f"prompt 里出现了语气指令：{forbidden}"


async def test_situation_failure_is_neutral(logged_in: TestEnv) -> None:  # noqa: ARG001
    """处境读不到时按中性处理，不假设忙也不假设闲。"""

    async def _boom() -> Situation:
        raise RuntimeError("状态库挂了")

    router = _Router(reply='{"respond": true, "reason": "ok"}')
    choice = await AutonomyTurnService(
        router=router, config_reader=_Config(), situation_reader=_boom
    ).choose(_private(), text="在吗")
    assert choice.model_status is ModelStatus.ok
    assert choice.availability == "available"


# ---------------------------------------------------------------- 人设进决策


def test_choice_prompt_has_no_behavioural_rules() -> None:
    """决策提示词里**不许**写行为规定。

    这里曾经写着「如果消息是别人之间的对话、广告、或已经有其他人回答了，
    通常不该插话」——那是把一种性格（谨慎、不抢话）写死进代码。
    爱说话的人在群里恰恰会插嘴，而那应该由人设决定。

    用户明确要求：「这类都要根据人设来，我想给 llm 一个高自由度」。
    这条测试是那道闸：谁再往提示词里加"通常不该 X"，这里就红。
    """
    from ling.kernel.autonomy import CHOICE_PROMPT

    forbidden = [
        "通常不该",
        "不要插话",
        "不该插话",
        "不要回复",
        "必须回复",
        "不应该回",
        "别插嘴",
    ]
    for phrase in forbidden:
        assert phrase not in CHOICE_PROMPT, f"提示词里写死了行为规定：{phrase}"


async def test_persona_is_injected_into_choice_prompt(logged_in: TestEnv) -> None:  # noqa: ARG001
    """人设要进决策 prompt——否则"要不要开口"是在没有性格的情况下判断的。"""
    router = _Router(reply='{"respond": false, "reason": "懒得说"}')
    await AutonomyTurnService(
        router=router,
        config_reader=_Config(),
        persona_reader=_persona("你在群里话多，爱接话，喜欢吐槽。"),
    ).choose(_group_ctx(), text="大家在聊周末去哪")
    assert router.calls
    system = router.calls[0]["messages"][0].content
    assert "爱接话" in system, "人设没进 system prompt"
    assert "喜欢吐槽" in system


async def test_persona_reaches_group_silence_decision(logged_in: TestEnv) -> None:  # noqa: ARG001
    """人设和"回不回"的结论在同一段 system 里，不是分开两条 message。

    模型对单条 system 的遵循度明显更高，而这里最需要它真的按人设来。
    """
    router = _Router(reply='{"respond": true, "reason": "想搭话"}')
    choice = await AutonomyTurnService(
        router=router,
        config_reader=_Config(),
        persona_reader=_persona("你话很多。"),
    ).choose(_group_ctx(), text="今天好热")
    assert len(router.calls[0]["messages"]) == 2, "应该是 system + user 两条"
    assert choice.respond is True


async def test_no_persona_does_not_invent_one(logged_in: TestEnv) -> None:  # noqa: ARG001
    """读不到人设就**不编默认性格**。

    编默认性格比"没有人设"更糟：没人会想到去改它，而它会一直生效。
    """
    from ling.kernel.autonomy import GROUP_CHOICE_PROMPT
    from ling.kernel.group_participation import CHOICE_OPTIONS, GROUP_OPTIONS

    router = _Router(reply='{"respond": false, "reason": "x"}')
    await AutonomyTurnService(
        router=router, config_reader=_Config(), persona_reader=_persona("")
    ).choose(_group_ctx(), text="随便说点什么")
    system = router.calls[0]["messages"][0].content
    assert system == GROUP_CHOICE_PROMPT + "\n" + GROUP_OPTIONS + CHOICE_OPTIONS, "空人设却添加了额外的行为设定"


# ---------------------------------------------------------------- traits 进决策


async def test_traits_reach_the_choice_prompt(logged_in: TestEnv) -> None:  # noqa: ARG001
    """`traits` 必须进"要不要开口"的判断。

    它一直是**存了但没人读**的字段：人设页有专门的 JSON 编辑器，
    而提示词里只有 system_prompt 和 boundaries。用户在那儿写
    `{"group_chat": "群里爱搭话"}` 完全无效。
    """
    router = _Router(reply='{"respond": false, "reason": "x"}')
    await AutonomyTurnService(
        router=router,
        config_reader=_Config(),
        persona_reader=_persona_with_traits(
            "你是一个角色。", {"group_chat": "群里很爱搭话"}
        ),
    ).choose(_group_ctx(), text="大家在聊周末去哪")
    assert router.calls
    system = router.calls[0]["messages"][0].content
    assert "group_chat" in system, f"traits 没进 prompt：{system[:200]}"
    assert "爱搭话" in system


async def test_empty_traits_add_nothing(logged_in: TestEnv) -> None:  # noqa: ARG001
    """没有 traits 时不能凭空多一段空话。"""
    router = _Router(reply='{"respond": false, "reason": "x"}')
    await AutonomyTurnService(
        router=router, config_reader=_Config(), persona_reader=_persona("你是一个角色。")
    ).choose(_group_ctx(), text="随便说点什么")
    system = router.calls[0]["messages"][0].content
    assert "性格倾向" not in system, system[:200]


async def test_real_persona_reader_includes_traits(logged_in: TestEnv) -> None:  # noqa: ARG001
    """用**真的** make_persona_reader 验一遍。

    上面那条用的是手写的假 reader，只能证明"我写的辅助函数会拼 traits"，
    证明不了生产路径会。这条直接读库。
    """
    from ling.domains.persona.service import PersonaService
    from ling.infra.db import session_scope
    from ling.infra.security import new_id
    from ling.kernel.autonomy import make_persona_reader

    pid = new_id("persona")
    async with session_scope() as session:
        svc = PersonaService(session)
        # 不再 `ensure_default()`：新装没有默认行（2026-11-11 去掉默认人设），
        # 它现在返回 `None`。自己建一行夹具人格即可。
        await svc.create(
            persona_id=pid,
            display_name="probe",
            system_prompt="你是一个角色。",
            traits={"group_chat": "群里很爱搭话"},
            boundaries=["不编造现实履历"],
        )

    async with session_scope() as session:
        text = await make_persona_reader(session, persona_id=pid)()
    assert "group_chat" in text, f"真的 reader 没带 traits：{text[:200]}"
    assert "爱搭话" in text


# ---------------------------------------------------------------- 情绪进决策


def test_affect_is_a_situation_field() -> None:
    """情绪必须是 `Situation` 的字段，否则"要不要开口"对情绪完全免疫。"""
    import dataclasses

    from ling.kernel.autonomy import Situation

    names = {f.name for f in dataclasses.fields(Situation)}
    assert "affect_text" in names, f"Situation 里没有情绪：{names}"


async def test_affect_reaches_the_choice_prompt(logged_in: TestEnv) -> None:  # noqa: ARG001
    """有情绪时要在判断依据里出现，且**只陈述状态**、不规定该怎么用。"""
    router = _Router(reply='{"respond": false, "reason": "累"}')
    await AutonomyTurnService(
        router=router,
        config_reader=_Config(),
        situation_reader=_situation_with_affect("有点低落"),
    ).choose(_private(), text="聊聊天吧")
    prompt = router.calls[0]["messages"][1].content
    assert "有点低落" in prompt, f"情绪没进判断依据：{prompt[:300]}"
    for forbidden in ("应该", "必须", "不许"):
        assert forbidden not in prompt, f"prompt 里出现了语气指令：{forbidden}"


async def test_context_line_does_not_forbid_affect_from_affecting_judgement(
    logged_in: TestEnv,
) -> None:
    """上下文里那句"情绪不影响判断"必须已经删掉。

    那是**代码在替人设决定**"情绪不许影响要不要回"——而用户的明确要求
    正好相反：「情绪只影响回复意愿和简短程度，这类都要根据人设来」。

    权限由程序执行。提示词仅传递与当轮表达相关的情绪。

    这里查**产出的提示文本**而不是源码：源码里留着解释这条历史的注释，
    搜源码会打到注释上（第一次就是这么红的）。
    """
    from ling.domains.affect.service import AffectService
    from ling.infra.db import session_scope

    async with session_scope() as session:
        await AffectService(session, actor_id="actor_ling").nudge(
            "tired", 0.6, cause="测试"
        )

    from tests.integration.test_core_memory import _compile, _window

    text = await _compile(logged_in, await _window(logged_in))
    # **必须先确认那句话真的产生了**，否则这条测试是空的——
    # 情绪没注入时也能通过，等于什么都没验。
    assert "累" in text or "疲倦" in text, f"未注入疲惫状态：{text[:300]}"
    assert "不影响判断" not in text, (
        "写死的「情绪不影响判断」又出现了——那是在替人设做决定"
    )


@pytest.mark.parametrize("respond", [True, False])
@pytest.mark.parametrize(("field", "status"), [
    ("", "absent"),
    (',"followup":{"after_minutes":0,"goal":"下次说的私事"}', "invalid"),
    (',"followup":{"after_minutes":true,"goal":"下次说的私事"}', "invalid"),
    (',"followup":{"after_minutes":1.5,"goal":"下次说的私事"}', "invalid"),
    (',"followup":{"after_minutes":1e309,"goal":"下次说的私事"}', "invalid"),
    (',"followup":{"after_minutes":1441,"goal":"下次说的私事"}', "invalid"),
    (',"followup":{"after_minutes":1,"goal":["下次说的私事"]}', "invalid"),
    (',"followup":{"after_minutes":1,"goal":{"话题":"下次说的私事"}}', "invalid"),
    (',"followup":{"after_minutes":1,"goal":true}', "invalid"),
    (',"followup":{"after_minutes":1,"goal":"话题\\u0000"}', "invalid"),
    (',"followup":{"after_minutes":5,"goal":"下次说的私事"}', "parsed"),
])
async def test_followup_choice_reports_only_status(logged_in, respond, field, status, caplog):
    router = _Router(reply='{"respond":' + str(respond).lower() + field + '}')
    result = await AutonomyTurnService(router=router, config_reader=_Config()).choose(
        _private(), text="下次说的私事",
    )
    assert result.respond is respond
    assert (result.followup is not None) == (status == "parsed")
    assert [r.getMessage() for r in caplog.records if "私聊跟进判断" in r.getMessage()] == [
        f"私聊跟进判断 route=choice status={status}"
    ]


@pytest.mark.parametrize(("raw", "minutes"), [("1", 1), ('" 60 "', 60), ("10.0", 10), ("1440", 1440)])
async def test_integral_wait_and_entire_condition_survive(raw, minutes):
    goal = "等对方有空再提".ljust(500, "甲")
    for text in (goal, goal + "除非对方已回绝"):
        router = _Router(reply='{"respond":false,"followup":{"after_minutes":' + raw + ',"goal":"' + text + '"}}')
        result = await AutonomyTurnService(router=router, config_reader=_Config()).choose(
            _private(), text="等我有空再说",
        )
        assert not result.respond
        if text == goal:
            assert result.followup and (result.followup.goal, result.followup.after_minutes) == (goal, minutes)
        else:
            assert result.followup is None
