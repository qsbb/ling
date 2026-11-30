"""AirGuard 接进 IM 运行链路：守卫不只是存在，而是真的在决策与投递两头被调用。

判据（先于实现写定）：

1. `shared_air_guard()` 是进程级单例——每次决策新建一个守卫等于永远只看到一句；
2. 客套收尾"晚安 → 晚安呀（她，已投递）→ 嗯"被拦下，理由是人话（会落到
   handled_reason 并显示在控制台），受控枚举留在 skip_code；
3. **区分力**：同样两句入站、但她那句没有被 `record_actor_utterance` 记进去时，
   "嗯"不被拦——证明拦截依赖"记录本方发言"这一步，而不是入站两句就够；
4. bridge 的接线（AST，跳过注释）：`_decide` 里的 `.choose(...)` 传了共享守卫、
   window_id 与 speaker_id；主回复路径在 `self._deliver(...)` **之后**调用
   `record_actor_utterance`，并以 `parts_sent > 0` 为条件。
   删掉任一处接线，第 4 组测试必须红（已用变异核对）。
"""

from __future__ import annotations

import ast
from pathlib import Path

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

BRIDGE = Path(__file__).resolve().parents[2] / "src" / "ling" / "kernel" / "bridge.py"


@pytest.fixture(autouse=True)
def _fresh_shared_guard(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(autonomy, "_shared_air_guard", None)


def test_shared_air_guard_is_a_process_singleton() -> None:
    first = shared_air_guard()
    assert isinstance(first, AirGuard)
    assert shared_air_guard() is first


async def _choose(text: str, ts: int):  # noqa: ANN202
    return await AutonomyTurnService().choose(
        DecisionContext(is_group=False, mentioned=False),
        text=text,
        air_guard=shared_air_guard(),
        window_id="win_priv",
        speaker_id="subject_1",
        is_bot_speaker=False,
        timestamp_ms=ts,
    )


@pytest.mark.asyncio
async def test_goodnight_closure_is_broken_after_her_reply_is_recorded() -> None:
    first = await _choose("晚安", 1_000)
    assert first.respond is True

    record_actor_utterance("win_priv", "晚安呀", actor_id="actor_ling", timestamp_ms=2_000)

    tail = await _choose("嗯", 3_000)
    assert tail.respond is False
    assert tail.skip_code == "polite_closure_loop"
    assert tail.model_status is ModelStatus.not_asked
    assert tail.reason == "客套已经收尾，不再接话"
    assert "AirGuard" not in tail.reason and "熔断" not in tail.reason


@pytest.mark.asyncio
async def test_without_recording_her_reply_the_tail_is_not_blocked() -> None:
    assert (await _choose("晚安", 1_000)).respond is True
    tail = await _choose("嗯", 3_000)
    # 只有对方一个说话人，凑不成闭环——守卫不该拦。
    assert tail.skip_code != "polite_closure_loop"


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
