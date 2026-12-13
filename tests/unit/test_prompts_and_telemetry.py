"""Prompt Cache 友好提示词模板与全链路轮次可观测性单元测试。"""

from __future__ import annotations

from pathlib import Path
from types import SimpleNamespace

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from ling.api.deps import current_auth, get_settings_dep
from ling.api.routes.telemetry import router as telemetry_router
from ling.domains.agenda.prompt_templates import (
    CREATIVE_PHOTO_SYSTEM_PREFIX,
    DIARY_SYSTEM_PREFIX,
    OPTIONAL_ACTIONS,
    SCHEDULE_SYSTEM_PREFIX,
    build_creative_photo_prompt,
    build_diary_prompt,
    build_schedule_generation_prompt,
    parse_optional_action,
)
from ling.domains.memory.extract import _EXTRACT_STATIC_PREFIX, build_prompt
from ling.ops.turn_telemetry import (
    TURN_TELEMETRY_FILENAME,
    TurnTelemetryStore,
    compute_cache_hit_ratio,
)

# ------------------------------------------------------------------ Prompt Cache 前缀一致性


def test_schedule_prompt_static_prefix_is_byte_identical() -> None:
    p1 = build_schedule_generation_prompt(
        persona_summary="安静的图书管理员",
        local_date="2026-11-29",
        reality_block="北京，晴，12°C",
        mood_note="有些困但心情平稳",
        recent_highlights="昨晚读完一本推理小说",
    )
    p2 = build_schedule_generation_prompt(
        persona_summary="活泼的咖啡师",
        local_date="2026-12-01",
    )
    prefix_bytes = SCHEDULE_SYSTEM_PREFIX.encode("utf-8")
    assert p1.encode("utf-8").startswith(prefix_bytes)
    assert p2.encode("utf-8").startswith(prefix_bytes)
    assert p1[: len(SCHEDULE_SYSTEM_PREFIX)].encode("utf-8") == p2[: len(SCHEDULE_SYSTEM_PREFIX)].encode("utf-8")
    assert "北京，晴，12°C" in p1[len(SCHEDULE_SYSTEM_PREFIX) :]
    assert "真实环境参考" not in p2


def test_diary_and_photo_prompts_static_prefix_is_byte_identical() -> None:
    d1 = build_diary_prompt(
        persona_summary="喜欢观察街景的插画师",
        local_date="2026-11-29",
        activities=["上午去旧书店淘书", "下午画了一张水彩草稿"],
        mood_note="满足",
        reality_block="杭州，小雨，15°C",
    )
    d2 = build_diary_prompt(
        persona_summary="夜猫子程序员",
        local_date="2026-11-30",
        activities="调试了一下午代码",
    )
    diary_prefix = DIARY_SYSTEM_PREFIX.encode("utf-8")
    assert d1.encode("utf-8").startswith(diary_prefix)
    assert d2.encode("utf-8").startswith(diary_prefix)

    c1 = build_creative_photo_prompt(
        persona_summary="摄影爱好者",
        activity_title="在阳台喝热可可",
        reality_block="上海，多云，14°C",
        mood_note="惬意",
    )
    c2 = build_creative_photo_prompt(
        persona_summary="极简主义者",
        activity_title="整理书桌",
    )
    photo_prefix = CREATIVE_PHOTO_SYSTEM_PREFIX.encode("utf-8")
    assert c1.encode("utf-8").startswith(photo_prefix)
    assert c2.encode("utf-8").startswith(photo_prefix)


def test_memory_extract_prompt_static_prefix_is_byte_identical() -> None:
    p_dm = build_prompt(user_text="我叫阿澄，喜欢下雨天", actor_text="记下了", is_group=False)
    p_group = build_prompt(user_text="大家晚上好", actor_text="晚上好呀", is_group=True)
    prefix_bytes = _EXTRACT_STATIC_PREFIX.encode("utf-8")
    assert p_dm.encode("utf-8").startswith(prefix_bytes)
    assert p_group.encode("utf-8").startswith(prefix_bytes)
    assert "群聊" in p_group[len(_EXTRACT_STATIC_PREFIX) :]
    assert "群聊" not in p_dm[len(_EXTRACT_STATIC_PREFIX) :]


# ------------------------------------------------------------------ 提示词约束与白名单


def test_parse_optional_action_whitelist_and_fallback() -> None:
    assert OPTIONAL_ACTIONS == (
        "none",
        "diary_write",
        "photo_share",
        "creative_sketch",
        "together_invite",
    )
    for action in OPTIONAL_ACTIONS:
        assert parse_optional_action(action) == action
        assert parse_optional_action(f"  {action.upper()}  ") == action

    for invalid in (None, "", "   ", "send_spam", "diary", 123, True, ["photo_share"], {"a": 1}):
        assert parse_optional_action(invalid) == "none"


def test_prompt_templates_include_core_constraints_and_reality_injection() -> None:
    sched = build_schedule_generation_prompt(
        persona_summary="温和的植物学研究生",
        local_date="2026-11-29",
        reality_block="苏州，微风，16°C",
    )
    assert "计划 ≠ 已完成事实" in sched
    assert "optional_action" in sched
    assert "action_hint" in sched
    for action in OPTIONAL_ACTIONS:
        assert f'"{action}"' in sched
    assert "至多" in sched and "刷屏" in sched
    assert "苏州，微风，16°C" in sched
    assert "严禁凭空编造" in sched

    diary = build_diary_prompt(
        persona_summary="温和的植物学研究生",
        local_date="2026-11-29",
        activities=["给多肉浇水", "整理标本笔记"],
        reality_block="苏州，微风，16°C",
    )
    assert "第一人称" in diary
    assert "绝不写未发生的事" in diary
    assert "严禁把角色猜测写成用户事实" in diary
    assert "给多肉浇水" in diary
    assert "苏州，微风，16°C" in diary

    photo = build_creative_photo_prompt(
        persona_summary="温和的植物学研究生",
        activity_title="在温室记录叶片脉络",
        reality_block="苏州，微风，16°C",
    )
    assert '"image_prompt"' in photo
    assert '"caption"' in photo
    assert "自然分享当下视角" in photo
    assert "在温室记录叶片脉络" in photo
    assert "苏州，微风，16°C" in photo


# ------------------------------------------------------------------ 轮次可观测性存储与路由


def test_compute_cache_hit_ratio_zero_protection_and_rounding() -> None:
    assert compute_cache_hit_ratio(prompt_tokens=0, cached_tokens=0) == 0.0
    assert compute_cache_hit_ratio(prompt_tokens=0, cached_tokens=500) == 0.0
    assert compute_cache_hit_ratio(prompt_tokens=300, cached_tokens=100) == 0.3333
    assert compute_cache_hit_ratio(prompt_tokens=100, cached_tokens=150) == 1.0
    assert compute_cache_hit_ratio(prompt_tokens=100, cached_tokens=-10) == 0.0


def test_turn_telemetry_store_record_ring_limit_and_summarize(tmp_path: Path) -> None:
    store = TurnTelemetryStore(tmp_path / TURN_TELEMETRY_FILENAME, max_entries=3)

    # 空状态安全返回
    assert store.list_recent() == []
    assert store.summarize() == {
        "total_turns": 0,
        "avg_total_ms": 0.0,
        "avg_recall_ms": 0.0,
        "avg_llm_ms": 0.0,
        "total_prompt_tokens": 0,
        "total_completion_tokens": 0,
        "total_cached_tokens": 0,
        "avg_cache_hit_ratio": 0.0,
    }

    # 写入 5 条，验证环形仅保留最新 3 条
    for idx in range(1, 6):
        rec = store.record(
            turn_id=f"turn-{idx}",
            channel="web",
            model_id="gpt-4.1",
            recall_ms=10.0 * idx,
            compile_ms=5.0,
            llm_ms=100.0 * idx,
            delivery_ms=2.0,
            prompt_tokens=1000,
            completion_tokens=100 * idx,
            cached_tokens=200 * idx if idx <= 5 else 0,
            memory_hits=idx,
            proactive_blocked_reason="quiet_hours" if idx == 5 else None,
        )
        assert rec.total_ms == pytest.approx(10.0 * idx + 5.0 + 100.0 * idx + 2.0)

    # 最新 3 条应为 turn-3, turn-4, turn-5
    recent_all = store.list_recent(limit=10)
    assert [item["turn_id"] for item in recent_all] == ["turn-5", "turn-4", "turn-3"]
    assert recent_all[0]["proactive_blocked_reason"] == "quiet_hours"
    assert recent_all[0]["cache_hit_ratio"] == 1.0
    assert recent_all[1]["cache_hit_ratio"] == 0.8
    assert recent_all[2]["cache_hit_ratio"] == 0.6

    recent_two = store.list_recent(limit=2)
    assert [item["turn_id"] for item in recent_two] == ["turn-5", "turn-4"]

    summary = store.summarize()
    assert summary["total_turns"] == 3
    assert summary["avg_recall_ms"] == pytest.approx(40.0)
    assert summary["avg_llm_ms"] == pytest.approx(400.0)
    assert summary["avg_total_ms"] == pytest.approx(447.0)
    assert summary["total_prompt_tokens"] == 3000
    assert summary["total_completion_tokens"] == 1200
    assert summary["total_cached_tokens"] == 2400
    assert summary["avg_cache_hit_ratio"] == pytest.approx(0.8)


def test_turn_telemetry_store_rejects_invalid_max_entries_and_handles_corrupt_file(
    tmp_path: Path,
) -> None:
    with pytest.raises(ValueError):
        TurnTelemetryStore(tmp_path / TURN_TELEMETRY_FILENAME, max_entries=0)

    bad_file = tmp_path / TURN_TELEMETRY_FILENAME
    bad_file.write_text("{not-valid-json", encoding="utf-8")
    store = TurnTelemetryStore(bad_file)
    assert store.list_recent() == []
    assert store.summarize()["total_turns"] == 0


def test_telemetry_route_returns_summary_and_recent_with_limit(tmp_path: Path) -> None:
    store = TurnTelemetryStore(tmp_path / TURN_TELEMETRY_FILENAME)
    store.record(
        turn_id="t-1",
        channel="web",
        model_id="claude-sonnet",
        recall_ms=12.5,
        compile_ms=3.5,
        llm_ms=320.0,
        delivery_ms=4.0,
        prompt_tokens=800,
        completion_tokens=120,
        cached_tokens=600,
        memory_hits=4,
    )
    store.record(
        turn_id="t-2",
        channel="qq",
        model_id="claude-sonnet",
        recall_ms=17.5,
        compile_ms=2.5,
        llm_ms=280.0,
        delivery_ms=5.0,
        prompt_tokens=1200,
        completion_tokens=180,
        cached_tokens=600,
        memory_hits=2,
    )

    app = FastAPI()
    app.include_router(telemetry_router, prefix="/v1")
    app.dependency_overrides[current_auth] = lambda: SimpleNamespace(
        user=SimpleNamespace(id="u-1", role="member")
    )
    app.dependency_overrides[get_settings_dep] = lambda: SimpleNamespace(data_dir=tmp_path)

    client = TestClient(app)
    resp = client.get("/v1/telemetry/turns?limit=1")
    assert resp.status_code == 200
    body = resp.json()
    assert body["summary"]["total_turns"] == 2
    assert body["summary"]["total_prompt_tokens"] == 2000
    assert body["summary"]["total_cached_tokens"] == 1200
    assert body["summary"]["avg_cache_hit_ratio"] == pytest.approx(0.6)
    assert len(body["recent"]) == 1
    assert body["recent"][0]["turn_id"] == "t-2"

    # limit 边界校验
    assert client.get("/v1/telemetry/turns?limit=0").status_code == 422
    assert client.get("/v1/telemetry/turns?limit=201").status_code == 422


def test_turn_metrics_keep_unknowns_out_of_means_and_attach_only_matching_receipts(tmp_path):
    import json

    path = tmp_path / TURN_TELEMETRY_FILENAME
    store = TurnTelemetryStore(path)
    path.write_text(json.dumps({"records": [{"turn_id": "legacy", "recall_ms": 0, "delivery_ms": 0}]}))
    store.record(turn_id="a", recall_ms=0, compile_ms=10, total_ms=11, attempt=1)
    store.record(turn_id="a", recall_ms=6, compile_ms=9, total_ms=12, attempt=2)
    store.record(turn_id="skipped", recall_status="skipped")
    assert store.get("legacy")["recall_ms"] is None
    assert store.get("a", attempt=1)["recall_ms"] == 0
    assert store.get("skipped")["recall_ms"] is None
    assert store.summarize()["avg_recall_ms"] == 3
    assert store.summarize()["avg_llm_ms"] is None
    values = dict(
        turn_id="a", delivery_status="partial", delivery_ms=7,
        first_delivery_ms=13, last_delivery_ms=13, total_ms=18, parts_sent=1, parts_total=2,
    )
    assert not store.record_delivery(**values, attempt=3)
    assert store.record_delivery(**values, attempt=1)
    assert store.get("a")["delivery_ms"] is None
    assert store.get("a", attempt=1)["delivery_ms"] == 7
    assert store.get("a", attempt=1)["total_ms"] == 18
    assert store.get("legacy")["delivery_ms"] is None
    assert len(store.list_recent()) == 4
