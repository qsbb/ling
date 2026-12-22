"""Sprint A4 单测：社交电量真累积与恢复、双层情绪与结构化自评、双向关系演化。"""

from __future__ import annotations

import json
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest
from pydantic import TypeAdapter

from ling.domains.persona.living_state import (
    DAY_BATTERY_BASELINE,
    LIVING_STATE_FILENAME,
    NIGHT_BATTERY_BASELINE,
    LivingPersonaState,
    LivingStateStore,
    SelfMoodAssessment,
    apply_subject_mood_inertia,
    update_social_battery,
)
from ling.domains.relationship.strata import (
    STRATA_FILENAME,
    RelationshipTemperature,
    StrataStore,
    derive_stance,
)
from ling.kernel.living_hooks import run_post_turn_metabolism


def test_update_social_battery_burst_drain_and_recovery() -> None:
    # 同钟点不同起始电量 → 输出必须不同（有状态累积，而非钟点公式覆盖）
    low_start = update_social_battery(0.25, elapsed_hours=0.5, turns_in_burst=1, local_hour=14)
    high_start = update_social_battery(0.85, elapsed_hours=0.5, turns_in_burst=1, local_hour=14)
    assert low_start < high_start

    # 连续高密对话（turns_in_burst 增大）→ 电量严格变小
    b1 = update_social_battery(0.85, elapsed_hours=0.1, turns_in_burst=1, local_hour=14)
    b3 = update_social_battery(0.85, elapsed_hours=0.1, turns_in_burst=3, local_hour=14)
    b8 = update_social_battery(0.85, elapsed_hours=0.1, turns_in_burst=8, local_hour=14)
    assert b1 > b3 > b8

    # 独处时间增长（turns=0）→ 向时段基线单调恢复且不超过基线
    r1 = update_social_battery(0.20, elapsed_hours=1.0, turns_in_burst=0, local_hour=14)
    r3 = update_social_battery(0.20, elapsed_hours=3.0, turns_in_burst=0, local_hour=14)
    r24 = update_social_battery(0.20, elapsed_hours=24.0, turns_in_burst=0, local_hour=14)
    assert 0.20 < r1 < r3 < r24 <= DAY_BATTERY_BASELINE

    # 休息/睡觉时恢复更快
    normal_rec = update_social_battery(0.20, elapsed_hours=1.5, turns_in_burst=0, local_hour=14)
    resting_rec = update_social_battery(
        0.20, elapsed_hours=1.5, turns_in_burst=0, local_hour=14, current_activity="resting",
    )
    assert resting_rec > normal_rec

    # 深夜基线严格低于白天基线
    night_steady = update_social_battery(0.10, elapsed_hours=24.0, turns_in_burst=0, local_hour=2)
    day_steady = update_social_battery(0.10, elapsed_hours=24.0, turns_in_burst=0, local_hour=14)
    assert night_steady <= NIGHT_BATTERY_BASELINE < day_steady <= DAY_BATTERY_BASELINE

    # 越界输入严格钳制到 [0.0, 1.0]
    assert 0.0 <= update_social_battery(1.5, elapsed_hours=0.0, turns_in_burst=0, local_hour=14) <= 1.0
    assert 0.0 <= update_social_battery(-0.2, elapsed_hours=0.0, turns_in_burst=5, local_hour=2) <= 1.0


def test_subject_mood_isolation_and_dampened_global_spillover(tmp_path: Path) -> None:
    # 兼容旧版没有 subject_moods 字段的 living_state.json
    legacy_path = tmp_path / LIVING_STATE_FILENAME
    legacy_path.write_text(
        json.dumps(
            {
                "actor_id": "actor_ling",
                "valence": 0.2,
                "arousal": 0.3,
                "mood_label": "平静",
                "social_battery": 0.85,
                "current_obsessions": [],
                "soft_catchphrases": [],
                "updated_at": "2026-11-29T10:00:00+00:00",
            }
        ),
        encoding="utf-8",
    )
    store = LivingStateStore(legacy_path)
    base = store.get("actor_ling")
    assert base is not None
    assert base.subject_moods == {}

    # 对 sub_b 先建一条情绪记录
    s1 = apply_subject_mood_inertia(
        base,
        subject_id="sub_b",
        delta_valence=0.5,
        delta_arousal=0.2,
        elapsed_hours=0.0,
        affect_global=False,
    )
    b_snapshot = dict(s1.subject_moods["sub_b"])

    # 对 sub_a 施加负向刺激（affect_global=False）：sub_b 与全局底色逐字节不变
    s2 = apply_subject_mood_inertia(
        s1,
        subject_id="sub_a",
        delta_valence=-0.8,
        delta_arousal=0.4,
        elapsed_hours=0.0,
        mood_label="有点委屈",
        affect_global=False,
    )
    assert s2.valence == s1.valence
    assert s2.arousal == s1.arousal
    assert s2.mood_label == s1.mood_label
    assert s2.subject_moods["sub_b"] == b_snapshot
    assert s2.subject_moods["sub_a"]["valence"] < s1.valence
    assert s2.subject_moods["sub_a"]["mood_label"] == "有点委屈"

    # affect_global=True 时，全局变化量非零且严格小于主体层变化量（阻尼外溢）
    s3 = apply_subject_mood_inertia(
        base,
        subject_id="sub_c",
        delta_valence=0.8,
        delta_arousal=0.4,
        elapsed_hours=0.0,
        affect_global=True,
    )
    global_delta = abs(s3.valence - base.valence)
    subject_delta = abs(float(s3.subject_moods["sub_c"]["valence"]) - base.valence)
    assert 0.0 < global_delta < subject_delta

    # API 序列化不得泄露 subject_moods
    dumped = TypeAdapter(LivingPersonaState | None).dump_python(s2, mode="json")
    assert isinstance(dumped, dict)
    assert "subject_moods" not in dumped


@pytest.mark.asyncio
async def test_post_turn_metabolism_self_assessment_teasing_and_group_isolation(tmp_path: Path) -> None:
    t0 = datetime(2026, 11, 29, 14, 0, tzinfo=UTC)

    # 1. 私聊 sub_priv：撒娇“讨厌~”绝不能被误判成负面
    res_tease = await run_post_turn_metabolism(
        session=None,
        data_dir=tmp_path,
        actor_id="actor_ling",
        subject_id="sub_priv",
        user_text="讨厌~你又逗我",
        reply_text="哈哈哪有逗你",
        is_group=False,
        purge_open=False,
        now=t0,
        local_hour=14,
    )
    assert res_tease.state_updated is True
    state1 = LivingStateStore(tmp_path / LIVING_STATE_FILENAME).get("actor_ling")
    assert state1 is not None
    assert float(state1.subject_moods["sub_priv"]["valence"]) == pytest.approx(0.2)
    priv_before_group = dict(state1.subject_moods["sub_priv"])
    global_before_group = (state1.valence, state1.arousal, state1.mood_label)

    # 2. 群聊噪音（is_group=True，不传 self_assessment）：绝不拖垮全局或污染 sub_priv
    res_group = await run_post_turn_metabolism(
        session=None,
        data_dir=tmp_path,
        actor_id="actor_ling",
        subject_id="sub_noisy",
        user_text="崩溃了烦死了好焦虑想哭",
        reply_text="抱抱",
        is_group=True,
        purge_open=False,
        now=t0 + timedelta(minutes=5),
        local_hour=14,
    )
    assert res_group.state_updated is True
    state2 = LivingStateStore(tmp_path / LIVING_STATE_FILENAME).get("actor_ling")
    assert state2 is not None
    assert (state2.valence, state2.arousal, state2.mood_label) == global_before_group
    assert state2.subject_moods["sub_priv"] == priv_before_group
    assert "sub_noisy" not in state2.subject_moods

    # 3. 显式传入与关键词相反的 SelfMoodAssessment → 必须跟随自评而非正则
    assessment = SelfMoodAssessment(
        valence_delta=0.85,
        arousal_delta=0.35,
        mood_label="被逗笑",
        affect_global=True,
        relationship_repair=1.5,
    )
    res_self = await run_post_turn_metabolism(
        session=None,
        data_dir=tmp_path,
        actor_id="actor_ling",
        subject_id="sub_priv",
        user_text="难过崩溃了讨厌死你了",
        reply_text="其实没有啦",
        is_group=False,
        purge_open=False,
        now=t0 + timedelta(minutes=10),
        local_hour=14,
        self_assessment=assessment,
    )
    assert res_self.state_updated is True
    state3 = LivingStateStore(tmp_path / LIVING_STATE_FILENAME).get("actor_ling")
    assert state3 is not None
    assert state3.valence > state2.valence
    assert state3.mood_label == "被逗笑"
    assert float(state3.subject_moods["sub_priv"]["valence"]) > float(priv_before_group["valence"])

    from dataclasses import replace

    store = LivingStateStore(tmp_path / LIVING_STATE_FILENAME)
    store.save(replace(state3, mood_source="owner", mood_label="今晚想听雨声"))
    await run_post_turn_metabolism(
        session=None, data_dir=tmp_path, actor_id="actor_ling", subject_id="sub_priv",
        user_text="再讲一个", reply_text="好", is_group=False, purge_open=False,
        now=t0 + timedelta(minutes=12), local_hour=14,
        self_assessment=SelfMoodAssessment(valence_delta=0.1, arousal_delta=0.1,
                                           mood_label="放松", affect_global=True),
    )
    saved = store.get("actor_ling")
    assert (saved.mood_source, saved.mood_label) == ("owner", "今晚想听雨声")

    # relationship_repair 已写入 StrataStore，且 purge_open=True 时不会写入
    strata = StrataStore(tmp_path / STRATA_FILENAME)
    assert strata.get_temperature("sub_priv").repair_score == pytest.approx(1.5)


@pytest.mark.asyncio
async def test_post_turn_metabolism_purge_blocks_relationship_temperature(tmp_path: Path) -> None:
    t0 = datetime(2026, 11, 29, 15, 0, tzinfo=UTC)
    await run_post_turn_metabolism(
        session=None,
        data_dir=tmp_path,
        actor_id="actor_ling",
        subject_id="sub_purge",
        user_text="对不起",
        reply_text="没事",
        is_group=False,
        purge_open=True,
        now=t0,
        self_assessment=SelfMoodAssessment(
            valence_delta=0.1,
            arousal_delta=0.0,
            relationship_friction=2.0,
            relationship_repair=1.0,
        ),
    )
    temp = StrataStore(tmp_path / STRATA_FILENAME).get_temperature("sub_purge")
    assert temp.friction_score == 0.0
    assert temp.repair_score == 0.0


def test_bidirectional_derive_stance_and_strata_temperature(tmp_path: Path) -> None:
    # 1. 向后兼容旧版 3 参数位置调用
    assert derive_stance(1, 100, 20) == "new"
    assert derive_stance(2, 5, 0) == "familiar"
    assert derive_stance(7, 15, 1) == "close"
    assert derive_stance(30, 50, 3) == "deep_trust"

    # 2. 长期未联系温和冷却，且有下限（不抹杀历史成 new）
    assert derive_stance(30, 50, 3, inactive_days=30) == "close"
    assert derive_stance(30, 50, 3, inactive_days=120) == "familiar"
    assert derive_stance(7, 15, 1, inactive_days=365) == "familiar"

    # 3. 冒犯降低立场，真诚修复抵消冒犯并恢复立场
    cooled = derive_stance(30, 50, 3, friction_score=2.0)
    assert cooled == "close"
    repaired = derive_stance(30, 50, 3, friction_score=2.0, repair_score=2.0)
    assert repaired == "deep_trust"

    # 4. StrataStore 读取缺少 temperatures 的旧 JSON 不报错，并原子写入温度记录
    strata_path = tmp_path / STRATA_FILENAME
    strata_path.write_text(json.dumps({"version": 1, "symbols": [], "milestones": []}), encoding="utf-8")
    store = StrataStore(strata_path)
    default_temp = store.get_temperature("sub_x")
    assert isinstance(default_temp, RelationshipTemperature)
    assert default_temp.friction_score == 0.0

    t1 = store.record_friction("sub_x", 2.0)
    assert t1.friction_score == pytest.approx(2.0)
    assert t1.net_friction == pytest.approx(2.0)

    t2 = store.record_repair("sub_x", 1.5)
    assert t2.repair_score == pytest.approx(1.5)
    assert t2.net_friction == pytest.approx(0.5)
    assert StrataStore(strata_path).get_temperature("sub_x").net_friction == pytest.approx(0.5)


@pytest.mark.parametrize("words", ["我很开心", "我不开心", "我很难过", "是的"])
async def test_user_emotion_is_not_a_self_assessment(tmp_path, words):
    result = await run_post_turn_metabolism(
        session=None, data_dir=tmp_path, actor_id="a", subject_id="s", user_text=words,
        reply_text="听到了", is_group=False, purge_open=False,
    )
    assert result.state_updated
    state = LivingStateStore(tmp_path / LIVING_STATE_FILENAME).get("a")
    assert state.valence == pytest.approx(0.2)
    assert state.arousal == pytest.approx(0.3)
    assert state.subject_moods["s"]["valence"] == pytest.approx(0.2)
