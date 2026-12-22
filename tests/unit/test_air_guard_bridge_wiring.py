"""AirGuard 接进 IM 运行链路：守卫不只是存在，而是真的在决策与投递两头被调用。

判据（先于实现写定）：

1. `shared_air_guard()` 是进程级单例——每次决策新建一个守卫等于永远只看到一句；
2. 客套收尾"晚安 → 晚安呀（她，已投递）→ 嗯"**按人设来**：守卫不硬停，
   而是把"已经在互相道别"作为处境事实交给人设驱动的决策；人设说不回就不回，
   想再黏一句也可以回；配置要求私聊必回（模型无权决定）时不变成硬停；
3. **区分力**：她那句没有被 `record_actor_utterance` 记进去时，决策里不出现
   收尾事实——证明信号依赖"记录本方发言"，而不是入站两句就够；多 Bot 互聊
   仍是硬停，且不再问模型；
4. bridge 的接线（AST，跳过注释）：`_decide` 里的 `.choose(...)` 传了共享守卫、
   window_id 与 speaker_id；主回复路径在 `self._deliver(...)` **之后**调用
   `record_actor_utterance`，并以 `parts_sent > 0` 为条件。
   删掉任一处接线，第 4 组测试必须红（已用变异核对）。
"""

from __future__ import annotations

import ast
from pathlib import Path
from types import SimpleNamespace

import pytest

import ling.kernel.autonomy as autonomy
from ling.kernel.autonomy import (
    AirGuard,
    AutonomyTurnService,
    ModelStatus,
    record_actor_utterance,
    shared_air_guard,
)
from ling.kernel.decision import DecisionContext
from ling.models.router import StreamOutcome
from ling.ports.model import ModelChunk

BRIDGE = Path(__file__).resolve().parents[2] / "src" / "ling" / "kernel" / "bridge.py"


@pytest.fixture(autouse=True)
def _fresh_shared_guard(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(autonomy, "_shared_air_guard", None)


def test_shared_air_guard_is_a_process_singleton() -> None:
    first = shared_air_guard()
    assert isinstance(first, AirGuard)
    assert shared_air_guard() is first


class _DecisionModel:
    """假的"回不回"模型：记下每次收到的处境描述，按预设给出 JSON 结论。"""

    def __init__(self, respond: bool) -> None:
        self.respond = respond
        self.prompts: list[str] = []

    async def stream(self, effective, *, profile, messages, allow_fallback):  # noqa: ANN001, ANN201, ARG002
        self.prompts.append(messages[-1].content)
        verdict = '{"respond": %s, "reason": "按人设判断"}' % ("true" if self.respond else "false")
        yield ModelChunk(delta=verdict), StreamOutcome()
        yield ModelChunk(done=True, finish_reason="stop"), StreamOutcome(text=verdict)


class _Config:
    def __init__(self, *, private_may_stay_silent: bool) -> None:
        self._effective = SimpleNamespace(
            dialogue=SimpleNamespace(
                private_may_stay_silent=private_may_stay_silent,
                group_mention_requires_reply=True,
                rest_may_skip=True,
            )
        )

    async def effective(self):  # noqa: ANN201
        return self._effective


async def _choose(text: str, ts: int, *, model=None, private_may_stay_silent: bool = True):  # noqa: ANN001, ANN202
    return await AutonomyTurnService(
        router=model,
        config_reader=_Config(private_may_stay_silent=private_may_stay_silent),
    ).choose(
        DecisionContext(is_group=False, mentioned=False, has_meaningful_text=True),
        text=text,
        air_guard=shared_air_guard(),
        window_id="win_priv",
        speaker_id="subject_1",
        is_bot_speaker=False,
        timestamp_ms=ts,
    )


CLOSURE_FACT = "对话走向：你们已经互相道别、客套收尾了几句"


@pytest.mark.asyncio
async def test_goodnight_closure_is_handed_to_the_persona_decision() -> None:
    """客套收尾按人设来：守卫不替她拍板，只把"已经在道别"交给决策。"""
    await _choose("晚安", 1_000, model=_DecisionModel(respond=True))
    record_actor_utterance("win_priv", "晚安呀", actor_id="actor_ling", timestamp_ms=2_000)

    model = _DecisionModel(respond=False)
    tail = await _choose("嗯", 3_000, model=model)

    assert model.prompts, "客套收尾时没有交给人设决策"
    assert CLOSURE_FACT in model.prompts[-1]
    assert tail.respond is False
    assert tail.model_status is ModelStatus.ok
    assert tail.skip_code == "model_chose_silence"


@pytest.mark.asyncio
async def test_persona_may_still_answer_after_goodnight() -> None:
    """同样的收尾，人设想再黏一句就回——守卫不是硬停。"""
    await _choose("晚安", 1_000, model=_DecisionModel(respond=True))
    record_actor_utterance("win_priv", "晚安呀", actor_id="actor_ling", timestamp_ms=2_000)

    model = _DecisionModel(respond=True)
    tail = await _choose("嗯", 3_000, model=model)

    assert CLOSURE_FACT in model.prompts[-1]
    assert tail.respond is True
    assert tail.model_status is ModelStatus.ok


@pytest.mark.asyncio
async def test_without_recording_her_reply_no_closure_fact_is_given() -> None:
    """区分力：她那句没记进去时凑不成闭环，决策里不该出现收尾事实。"""
    await _choose("晚安", 1_000, model=_DecisionModel(respond=True))
    model = _DecisionModel(respond=True)
    await _choose("嗯", 3_000, model=model)
    assert CLOSURE_FACT not in model.prompts[-1]


@pytest.mark.asyncio
async def test_closure_does_not_override_config_that_requires_private_replies() -> None:
    """模型无权决定时（配置要求私聊必回），收尾事实不变成硬停。"""
    await _choose("晚安", 1_000, private_may_stay_silent=False)
    record_actor_utterance("win_priv", "晚安呀", actor_id="actor_ling", timestamp_ms=2_000)
    tail = await _choose("嗯", 3_000, private_may_stay_silent=False)
    assert tail.respond is True
    assert tail.skip_code != "polite_closure_loop"


@pytest.mark.asyncio
async def test_bot_ping_pong_is_still_a_hard_stop() -> None:
    """机器之间的死循环与人设无关，仍然不经模型直接停。"""
    guard = shared_air_guard()
    for idx in range(4):
        guard.observe(
            "win_grp", f"观点{idx}", speaker_id="bot_a" if idx % 2 == 0 else "bot_b",
            is_bot=True, timestamp_ms=10_000 + idx * 1_000,
        )
    model = _DecisionModel(respond=True)
    blocked = await AutonomyTurnService(
        router=model, config_reader=_Config(private_may_stay_silent=True)
    ).choose(
        DecisionContext(is_group=True, mentioned=True),
        text="我也同意",
        air_guard=guard,
        window_id="win_grp",
        speaker_id="bot_b",
        is_bot_speaker=True,
        timestamp_ms=14_500,
    )
    assert blocked.respond is False
    assert blocked.skip_code == "bot_ping_pong"
    assert blocked.reason == "像是几个机器人在互相接话，先停下"
    assert not model.prompts, "硬停不该再问模型"


def test_record_actor_utterance_ignores_blank_text() -> None:
    record_actor_utterance("win_priv", "   ", actor_id="actor_ling", timestamp_ms=1)
    assert "win_priv" not in shared_air_guard()._windows


# ---------------------------------------------------------------- 接线（AST）


def _bridge_tree() -> ast.Module:
    return ast.parse(BRIDGE.read_text(encoding="utf-8"))


def _call_name(node: ast.Call) -> str | None:
    func = node.func
    if isinstance(func, ast.Attribute):
        return func.attr
    if isinstance(func, ast.Name):
        return func.id
    return None


def _functions(tree: ast.Module, name: str) -> list[ast.AsyncFunctionDef | ast.FunctionDef]:
    return [
        node
        for node in ast.walk(tree)
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)) and node.name == name
    ]


def test_bridge_decide_passes_the_shared_guard_into_choose() -> None:
    (decide,) = _functions(_bridge_tree(), "_decide")
    chooses = [
        node for node in ast.walk(decide) if isinstance(node, ast.Call) and _call_name(node) == "choose"
    ]
    assert len(chooses) == 1, "期望 _decide 里恰好一处 .choose(...)"
    keywords = {kw.arg: kw.value for kw in chooses[0].keywords}
    guard = keywords.get("air_guard")
    assert isinstance(guard, ast.Call) and _call_name(guard) == "shared_air_guard"
    assert "window_id" in keywords
    assert "speaker_id" in keywords


def test_bridge_records_her_reply_only_after_confirmed_delivery() -> None:
    tree = _bridge_tree()
    found = False
    for function in ast.walk(tree):
        if not isinstance(function, (ast.FunctionDef, ast.AsyncFunctionDef)):
            continue
        deliver_lines = [
            node.lineno
            for node in ast.walk(function)
            if isinstance(node, ast.Call)
            and _call_name(node) == "_deliver"
            and any(kw.arg == "text" and isinstance(kw.value, ast.Name) and kw.value.id == "reply_text"
                    for kw in node.keywords)
        ]
        if not deliver_lines:
            continue
        for node in ast.walk(function):
            if not isinstance(node, ast.If):
                continue
            guarded = ast.unparse(node.test)
            records = [
                call
                for stmt in node.body
                for call in ast.walk(stmt)
                if isinstance(call, ast.Call) and _call_name(call) == "record_actor_utterance"
            ]
            if records and "parts_sent" in guarded and node.lineno > min(deliver_lines):
                found = True
    assert found, "主回复路径没有在投递确认后记录她的发言"
