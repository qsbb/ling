"""Observable inputs are typed, bounded, audience-specific and source-neutral."""

from dataclasses import replace
from datetime import UTC, datetime, timedelta

import pytest

from ling.domains.agenda.observation import (
    ObservationRegistry,
    ObservationSource,
    ObserveRequest,
    OfferedFact,
    estimate_fact_tokens,
)

NOW = datetime(2028, 3, 7, 12, tzinfo=UTC)


def request(**changes):
    return replace(ObserveRequest(
        actor_id="main", mode="outline", now=NOW, timezone="UTC",
        scope_start=NOW, scope_end=NOW + timedelta(hours=6), budget=900,
    ), **changes)


@pytest.mark.asyncio
async def test_one_registered_source_has_typed_private_unknown_and_timing():
    async def local(_):
        return [
            OfferedFact("raw-zero", "main", "new signal", "1", label="凝露采能余度", value=0, unit="格"),
            OfferedFact("raw-false", "main", "new signal", "2", label="离线航灯", value=False),
            OfferedFact("nope", "main", "new signal", "2", label="还没看", status="unknown"),
            OfferedFact("unmeasured", "main", "new signal", "2", label="没有记录", status="missing"),
            OfferedFact("old", "main", "new signal", "2", label="过期值", text="别复用的旧内容", valid_until=NOW),
            OfferedFact("future", "main", "new signal", "2", label="稍后的状态", value=8,
                        valid_from=NOW + timedelta(hours=2)),
            OfferedFact("other", "another", "new signal", "4", text="错误角色"),
        ]

    async def failed(_):
        raise OSError("secret trace")

    registry = ObservationRegistry((
        ObservationSource("internal.test", "新模块", local, frozenset({"actor", "recipient"})),
        ObservationSource("internal.failure", "检验失败", failed, frozenset({"actor", "recipient"})),
    ))
    result = await registry.observe(request())
    data = {row["label"]: row for row in result.model_facts()}
    assert data["凝露采能余度"]["value"] == 0 and type(data["凝露采能余度"]["value"]) is int
    assert data["离线航灯"]["value"] is False
    assert [data[key]["status"] for key in ("还没看", "没有记录", "过期值", "稍后的状态", "检验失败")] == [
        "unknown", "missing", "expired", "upcoming", "read_failed",
    ]
    assert all("value" not in row and "text" not in row for row in data.values() if row["status"] != "known")
    assert "raw-zero" not in str(data) and "错误角色" not in str(data) and "secret trace" not in str(data)
    assert result.source_failure
    visible = await registry.observe(request(audience="recipient", subject_id="other"))
    assert visible.model_facts() == [] and not visible.source_failure


@pytest.mark.asyncio
async def test_scopes_known_audience_before_budget_and_versions():
    async def offered(_):
        return [
            OfferedFact("busy", "main", "direct", "3", text="保护实际进度", required=True, visibility="public"),
            OfferedFact("cross", "main", "direct", "1", text="他人不可得",
                        visibility="subject_private", subject_id="b"),
            OfferedFact("match", "main", "direct", "3", text="可以参考飞行校准",
                        visibility="subject_private", subject_id="a"),
            OfferedFact("unrelated", "main", "direct", "3", text="随笔" * 200, visibility="public"),
        ]

    registry = ObservationRegistry((
        ObservationSource("plain", "plain", offered, frozenset({"actor", "recipient"})),
    ))
    r = request(audience="recipient", subject_id="a", target="飞行校准", budget=150)
    tight = await registry.observe(r)
    full = await registry.observe(replace(r, budget=1200))
    assert tight.stamp == full.stamp
    assert [f["text"] for f in tight.model_facts()] == ["保护实际进度", "可以参考飞行校准"]
    assert tight.deferred_count == 1 and estimate_fact_tokens(tight.model_facts()) <= 150
    clipped = tight.trim_one()
    assert clipped.stamp == full.stamp and clipped.aliases == {"f1"}
    assert clipped.trim_one() is clipped
    no_match = await registry.observe(replace(r, subject_id="c"))
    assert no_match.model_facts() == tight.model_facts()[:1]


@pytest.mark.asyncio
async def test_strict_observation_dedupes_resampling_and_derived_roots_before_versioning():
    root = OfferedFact(
        "rain-a", "main", "院子雨声", "1", text="屋檐有雨声", original_ref="sensory:rain-a",
        evidence="observed", observed_at=NOW - timedelta(minutes=5),
    )
    readings = [root]
    summaries: list[OfferedFact] = []

    async def original(_):
        return readings

    async def index(_):
        return summaries

    reg = ObservationRegistry((
        ObservationSource("original", "原件", original),
        ObservationSource("index", "摘要", index),
    ))
    req = request(strict_time=True, budget=900)
    first = await reg.observe(req)
    assert len(first.facts) == 1
    expected = {("original", root.key): first.facts[0].binding()}
    readings[0] = replace(root, observed_at=NOW - timedelta(minutes=1))
    summaries.extend(
        replace(root, key=f"summary-{v}", revision=str(v), text=f"派生摘要 {v}", evidence="derived")
        for v in (2, 3)
    )
    repeat = await reg.observe(req)
    assert repeat.stamp == first.stamp and repeat.deferred_count == 0
    assert [item["text"] for item in repeat.model_facts()] == [root.text]
    assert await reg.check_bindings(replace(req, budget=0), expected) is True
    readings.append(replace(root, key="rain-b", original_ref="sensory:rain-b"))
    assert len((second := await reg.observe(req)).facts) == 2 and second.stamp != first.stamp
    readings[:] = []
    assert not (await reg.observe(req)).model_facts()
    assert await reg.check_bindings(req, expected) is False


@pytest.mark.asyncio
async def test_planning_coexists_with_eight_new_goals_and_an_older_draft_when_space_is_tight():
    async def goals(_):
        return [OfferedFact(
            str(i), "main", "仍在意的目标", "g", observed_at=NOW - timedelta(minutes=i),
            text=f"第{i}份小样的颜色想仔细比一下，留意不同时间的光线变化。",
        ) for i in range(8)]

    async def drafts(_):
        return [OfferedFact("d", "main", "稿件", "r", text="上次停在第三行，还可以接着写。",
                            observed_at=NOW - timedelta(hours=28))]

    registry = ObservationRegistry((ObservationSource("goals", "目标", goals),
                                    ObservationSource("work_progress", "可续稿", drafts)))
    small = await registry.observe(request(strict_time=True, budget=200))
    full = await registry.observe(request(strict_time=True, budget=None))
    assert len(full.facts) == 9
    assert {fact.source for fact in small.facts} == {"goals", "work_progress"}
    assert small.stamp == full.stamp and dict(small.coverage)["goals"] == "partial"
    trimmed = full
    while len(trimmed.facts) > 2:
        trimmed = trimmed.trim_one()
    assert {fact.source for fact in trimmed.facts} == {"goals", "work_progress"}


@pytest.mark.asyncio
async def test_strict_future_scope_and_recheck_do_not_export_stale_or_future_content():
    async def authored(_):
        return [
            OfferedFact("old", "main", "证据", "1", text="不可用的短期内容", label="短期",
                        valid_until=NOW + timedelta(hours=1)),
            OfferedFact("future", "main", "证据", "1", text="还没发生的内容",
                        observed_at=NOW + timedelta(hours=1)),
            OfferedFact("required", "main", "拦截", "1", text="必须完整观察", required=True),
        ]
    reg = ObservationRegistry((ObservationSource("known", "有界", authored),))
    req = request(strict_time=True, scope_start=NOW + timedelta(hours=2))
    saved = await reg.observe(req)
    assert [item["text"] for item in saved.model_facts() if "text" in item] == ["必须完整观察"]
    assert any(item["status"] == "expired" for item in saved.model_facts())
    assert (await reg.observe(replace(req, budget=0))).required_omitted
