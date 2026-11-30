"""Sprint B2（有分寸的记忆）与 B4（工具视图编译器 / 急停 / 预算）单元测试。"""

from __future__ import annotations

import asyncio
import copy
import threading

import pytest

from ling.domains.memory.mention_policy import (
    adjust_mention_policy_from_reaction,
    clause_level_personal_fact_gate,
    effective_decay_half_life_days,
    select_recall_phrasing_tier,
    with_recall_budget_breaker,
)
from ling.kernel.tool_view import (
    EmergencyStopRegistry,
    ToolRunBudget,
    compile_tool_view,
)

# ---------------------------------------------------------------------------
# B2: mention_policy
# ---------------------------------------------------------------------------


def test_effective_decay_half_life_days() -> None:
    assert effective_decay_half_life_days("standard") == 30.0
    assert effective_decay_half_life_days("promise_slow") == 90.0
    assert effective_decay_half_life_days("scar_slow") == 180.0
    with pytest.raises(ValueError):
        effective_decay_half_life_days("unknown")  # type: ignore[arg-type]


def test_adjust_mention_policy_demotes_step_by_step_on_negative_reactions() -> None:
    p1, r1 = adjust_mention_policy_from_reaction("direct", "哎呀好尴尬，别提这个了")
    assert p1 == "soft_echo"
    assert r1.startswith("demoted:")

    p2, r2 = adjust_mention_policy_from_reaction(p1, "你搞错了，根本不是那样")
    assert p2 == "tone_only"
    assert r2.startswith("demoted:")

    p3, r3 = adjust_mention_policy_from_reaction(p2, "不想聊这个")
    assert p3 == "avoid_unless_asked"
    assert r3.startswith("demoted:")

    p4, r4 = adjust_mention_policy_from_reaction(p3, "真的别再提了")
    assert p4 == "avoid_unless_asked"
    assert r4 == "unchanged:already_avoid_unless_asked"


def test_adjust_mention_policy_warm_confirmation_and_lock() -> None:
    promoted, reason = adjust_mention_policy_from_reaction("soft_echo", "对呀，亏你还记得！")
    assert promoted == "direct"
    assert reason == "promoted:warm_confirmation"

    # 绝不从 avoid_unless_asked 自动升权
    locked, lock_reason = adjust_mention_policy_from_reaction(
        "avoid_unless_asked", "对呀，亏你还记得"
    )
    assert locked == "avoid_unless_asked"
    assert lock_reason == "unchanged:avoid_unless_asked_locked"

    # tone_only 不直接跳升；neutral 回复保持不变
    tone_kept, _ = adjust_mention_policy_from_reaction("tone_only", "对呀")
    assert tone_kept == "tone_only"
    neutral_kept, _ = adjust_mention_policy_from_reaction("soft_echo", "嗯嗯今天天气不错")
    assert neutral_kept == "soft_echo"


def test_select_recall_phrasing_tier() -> None:
    assert (
        select_recall_phrasing_tier(confidence=0.9, age_days=5.0, policy="direct")
        == "assertive"
    )
    # 置信度中等或较久远 -> tentative
    assert (
        select_recall_phrasing_tier(confidence=0.6, age_days=5.0, policy="direct")
        == "tentative"
    )
    assert (
        select_recall_phrasing_tier(confidence=0.95, age_days=45.0, policy="direct")
        == "tentative"
    )
    # soft_echo 即使高置信也保持试探
    assert (
        select_recall_phrasing_tier(confidence=0.95, age_days=2.0, policy="soft_echo")
        == "tentative"
    )
    # tone_only -> tone_only；avoid_unless_asked 或极低置信 -> withhold
    assert (
        select_recall_phrasing_tier(confidence=0.8, age_days=3.0, policy="tone_only")
        == "tone_only"
    )
    assert (
        select_recall_phrasing_tier(
            confidence=0.95, age_days=1.0, policy="avoid_unless_asked"
        )
        == "withhold"
    )
    assert (
        select_recall_phrasing_tier(confidence=0.2, age_days=1.0, policy="direct")
        == "withhold"
    )


@pytest.mark.parametrize(
    ("clause", "expected_ok", "expected_reason"),
    [
        ("我朋友说他最讨厌香菜", False, "reported_speech"),
        ("听说上海冬天特别湿冷", False, "reported_speech"),
        ("同事说那家店味道一般", False, "reported_speech"),
        ("假设我是宇航员的话", False, "role_play"),
        ("我现在扮演一个高冷剑客", False, "role_play"),
        ("如果我是猫娘", False, "role_play"),
        ("今天有点累，不想动了", False, "temporary_state"),
        ("此刻好饿啊", False, "temporary_state"),
        ("刚才喝了一杯冰水", False, "temporary_state"),
        ("我打算以后去学日语", False, "unfulfilled_intent"),
        ("想改天再去那家咖啡店", False, "unfulfilled_intent"),
        ("准备试试用胶片相机拍照", False, "unfulfilled_intent"),
        ("   ", False, "empty_clause"),
        ("我养了一只叫汤圆的橘猫", True, "accepted"),
        ("我对海鲜和芒果过敏", True, "accepted"),
        ("我在杭州做了三年后端开发", True, "accepted"),
    ],
)
def test_clause_level_personal_fact_gate(
    clause: str, expected_ok: bool, expected_reason: str
) -> None:
    ok, reason = clause_level_personal_fact_gate(clause)
    assert ok is expected_ok
    assert reason == expected_reason


def test_with_recall_budget_breaker_success_and_timeout() -> None:
    async def _fast() -> list[str]:
        await asyncio.sleep(0.005)
        return ["mem-1"]

    async def _slow() -> list[str]:
        await asyncio.sleep(0.5)
        return ["mem-late"]

    async def _run() -> None:
        res_ok, timed_out_ok = await with_recall_budget_breaker(
            _fast(), timeout_seconds=0.2, fallback=[]
        )
        assert res_ok == ["mem-1"]
        assert timed_out_ok is False

        res_to, timed_out_to = await with_recall_budget_breaker(
            _slow(), timeout_seconds=0.02, fallback=[]
        )
        assert res_to == []
        assert timed_out_to is True

    asyncio.run(_run())


# ---------------------------------------------------------------------------
# B4: tool_view
# ---------------------------------------------------------------------------


def test_emergency_stop_registry_scopes_and_thread_safety() -> None:
    reg = EmergencyStopRegistry()
    assert reg.is_stopped("global") is False
    assert reg.is_stopped("win-1") is False

    reg.activate("win-1")
    assert reg.is_stopped("win-1") is True
    assert reg.is_stopped("win-2") is False
    assert reg.is_stopped("global") is False

    reg.clear("win-1")
    assert reg.is_stopped("win-1") is False

    # global 覆盖所有窗口
    reg.activate("global")
    assert reg.is_stopped("win-1") is True
    assert reg.is_stopped("win-2") is True
    reg.clear("global")
    assert reg.is_stopped("win-1") is False

    # 并发读写不抛异常且最终一致
    def _worker(idx: int) -> None:
        scope = f"w-{idx % 4}"
        reg.activate(scope)
        reg.is_stopped(scope)
        reg.clear(scope)

    threads = [threading.Thread(target=_worker, args=(i,)) for i in range(16)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    assert all(not reg.is_stopped(f"w-{i}") for i in range(4))


def test_compile_tool_view_fail_closed_and_mutation_free_enum_injection() -> None:
    original_tools = [
        {
            "type": "function",
            "function": {
                "name": "send_message",
                "parameters": {
                    "type": "object",
                    "properties": {
                        "channel": {"type": "string", "enum": ["stale"]},
                        "target": {"type": "string"},
                    },
                },
            },
        },
        {
            "type": "function",
            "function": {
                "name": "delete_all",
                "parameters": {"type": "object", "properties": {}},
            },
        },
    ]
    snapshot = copy.deepcopy(original_tools)
    dyn_enums = {
        "send_message": {
            "channel": [],  # 空列表应安全移除已有 enum
            "target": ["alice", "bob"],
        }
    }

    # 急停激活 -> fail-closed []
    assert (
        compile_tool_view(
            original_tools,
            role="assistant",
            allowed_tools={"send_message"},
            dynamic_enums=dyn_enums,
            stop_active=True,
        )
        == []
    )

    # 空 allowed_tools -> fail-closed []
    assert (
        compile_tool_view(
            original_tools,
            role="assistant",
            allowed_tools=set(),
            dynamic_enums=dyn_enums,
            stop_active=False,
        )
        == []
    )

    compiled = compile_tool_view(
        original_tools,
        role="assistant",
        allowed_tools={"send_message"},
        dynamic_enums=dyn_enums,
        stop_active=False,
    )
    assert len(compiled) == 1
    assert compiled[0]["function"]["name"] == "send_message"
    props = compiled[0]["function"]["parameters"]["properties"]
    assert "enum" not in props["channel"]
    assert props["target"]["enum"] == ["alice", "bob"]

    # 原入参未被原地修改
    assert original_tools == snapshot


def test_tool_run_budget_dedup_and_caps() -> None:
    budget = ToolRunBudget(max_calls_per_turn=3, max_calls_per_tool=2)

    ok1, r1 = budget.check_and_record("search", {"q": "cat", "limit": 5})
    assert (ok1, r1) == (True, "allowed")

    # 键顺序不同但语义相同 -> 判定重复且不消耗预算
    dup, r_dup = budget.check_and_record("search", {"limit": 5, "q": "cat"})
    assert (dup, r_dup) == (False, "duplicate_call")
    assert budget.total_calls == 1
    assert budget.calls_for_tool("search") == 1

    ok2, _ = budget.check_and_record("search", {"q": "dog", "limit": 5})
    assert ok2 is True
    # 单工具上限=2
    over_tool, r_tool = budget.check_and_record("search", {"q": "bird", "limit": 5})
    assert (over_tool, r_tool) == (False, "tool_budget_exceeded")

    ok3, _ = budget.check_and_record("note", {"text": "hi"})
    assert ok3 is True
    # 单轮总上限=3
    over_turn, r_turn = budget.check_and_record("note", {"text": "bye"})
    assert (over_turn, r_turn) == (False, "turn_budget_exceeded")

    budget.reset()
    assert budget.total_calls == 0
    ok_after_reset, _ = budget.check_and_record("search", {"q": "cat", "limit": 5})
    assert ok_after_reset is True
