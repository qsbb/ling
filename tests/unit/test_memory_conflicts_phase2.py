"""Phase 2 后端单元测试（P2-C1 ~ P2-C6）。"""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from unittest.mock import AsyncMock, patch

import pytest
from pydantic import ValidationError

from ling.api.routes.manage import MemoryConflictResolveRequest
from ling.contracts.v1 import Origin, Visibility
from ling.domains.memory.conflicts import (
    ConflictNotFoundError,
    detect_conflicts_in_rows,
    find_conflicting_hit_ids,
    resolve_conflict,
    scan_subject_conflicts,
)
from ling.domains.memory.evidence import evidence_group, render_evidence
from ling.domains.memory.extract import fallback_candidates, gate, parse_candidates
from ling.domains.memory.recall import MemoryHit
from ling.domains.memory.service import MemoryService
from ling.infra.models import MemoryRow

# ------------------------------------------------------------------ 辅助构造


def _hit(
    memory_id: str,
    text: str,
    *,
    confidence: float = 0.95,
    origin: Origin = Origin.user_statement,
    kind: str = "assertion",
    valid_until: datetime | None = None,
    fact_slot: str | None = None,
    visibility: Visibility = Visibility.subject_private,
) -> MemoryHit:
    return MemoryHit(
        memory_id=memory_id,
        kind=kind,
        text=text,
        origin=origin,
        visibility=visibility,
        confidence=confidence,
        source_event_ids=[f"turn:{memory_id}"],
        score=0.8,
        valid_until=valid_until,
        fact_slot=fact_slot,
    )


def _row(
    memory_id: str,
    *,
    subject_id: str = "subj_1",
    kind: str = "assertion",
    slot: str | None = "lives_in",
    value: str | None = "北京",
    text: str = "用户住在 北京",
    origin: str = "user_statement",
    visibility: str = "subject_private",
    confidence: float = 0.9,
    retention_days: int = 365,
    retracted: bool = False,
    archived_at: datetime | None = None,
    valid_until: datetime | None = None,
    created_at: datetime | None = None,
    source_event_ids: list[str] | None = None,
) -> MemoryRow:
    row = MemoryRow(
        id=memory_id,
        subject_id=subject_id,
        kind=kind,
        text=text,
        origin=origin,
        visibility=visibility,
        confidence=confidence,
        source_event_ids=source_event_ids if source_event_ids is not None else [f"turn:{memory_id}"],
        source_window_id="win_1",
        source_visibility=visibility,
        slot=slot,
        value=value,
        valid_until=valid_until,
        retracted=retracted,
        archived_at=archived_at,
        retention_days=retention_days,
        fact_phase="current",
        access_count=0,
    )
    row.created_at = created_at or datetime(2026, 11, 1, 10, 0, tzinfo=UTC)
    return row


class _FakeScalarResult:
    def __init__(self, rows: list[MemoryRow]) -> None:
        self._rows = rows

    def scalars(self) -> list[MemoryRow]:
        return list(self._rows)


class _FakeSession:
    def __init__(self, rows: list[MemoryRow]) -> None:
        self._rows = rows
        self.added: list[object] = []
        self.flushed = 0

    async def execute(self, _stmt: object) -> _FakeScalarResult:
        return _FakeScalarResult(self._rows)

    def add(self, obj: object) -> None:
        self.added.append(obj)

    async def flush(self) -> None:
        self.flushed += 1


# ------------------------------------------------------------------ P2-C1


@pytest.mark.parametrize(
    ("raw_json", "expected_attr"),
    [
        ('[{"slot":"likes","value":"咖啡"}]', ""),
        ('[{"slot":"likes","value":"咖啡","attribution":""}]', ""),
        ('[{"slot":"likes","value":"咖啡","attribution":"   "}]', ""),
        ('[{"slot":"likes","value":"咖啡","attribution":"unknown"}]', "unknown"),
        ('[{"slot":"likes","value":"咖啡","attribution":"assistant"}]', "assistant"),
        ('[{"slot":"likes","value":"咖啡","attribution":"third_party"}]', "third_party"),
        ('[{"slot":"likes","value":"咖啡","attribution":"bot"}]', "bot"),
    ],
)
def test_p2_c1_strict_attribution_parse_and_gate(raw_json: str, expected_attr: str) -> None:
    parsed = parse_candidates(raw_json)
    assert len(parsed) == 1
    assert parsed[0].attribution == expected_attr

    result = gate(parsed, user_text="我喜欢咖啡")
    assert result.accepted == []
    assert len(result.rejected) == 1
    assert result.rejected[0][1]


def test_p2_c1_explicit_user_and_fallback_pass_gate() -> None:
    parsed = parse_candidates('[{"slot":"likes","value":"咖啡","attribution":"user"}]')
    assert len(parsed) == 1
    assert parsed[0].attribution == "user"
    assert len(gate(parsed, user_text="我喜欢咖啡").accepted) == 1

    fb = fallback_candidates("我喜欢咖啡")
    assert fb and all(c.attribution == "user" for c in fb)
    assert len(gate(fb, user_text="我喜欢咖啡").accepted) == 1


# ------------------------------------------------------------------ P2-C2


@pytest.mark.asyncio
async def test_p2_c2_compact_low_value_min_confidence_min_retention_full_sources() -> None:
    now = datetime(2026, 11, 29, 12, 0, tzinfo=UTC)
    old_created = now - timedelta(days=365)

    # 3 条低价值多值 likes，来源总数 > 40 且含重复
    r1 = _row(
        "m1", slot="likes", value="猫", text="用户喜欢 猫",
        confidence=0.5, retention_days=90, created_at=old_created,
        source_event_ids=[f"ev_{i}" for i in range(20)],
    )
    r2 = _row(
        "m2", slot="likes", value="狗", text="用户喜欢 狗",
        confidence=0.6, retention_days=180, created_at=old_created,
        source_event_ids=["ev_0", "ev_1"] + [f"ev_{i}" for i in range(20, 40)],
    )
    r3 = _row(
        "m3", slot="likes", value="鸟", text="用户喜欢 鸟",
        confidence=0.9, retention_days=365, created_at=old_created,
        source_event_ids=[f"ev_{i}" for i in range(40, 50)],
    )

    session = _FakeSession([r1, r2, r3])
    svc = MemoryService(session, embedder=False, reranker=False)
    res = await svc.compact_low_value(now=now, min_age_days=60, importance_floor=0.5, min_group=3)

    assert res == {"groups": 1, "archived": 3}
    assert len(session.added) == 1
    summary = session.added[0]
    assert isinstance(summary, MemoryRow)
    assert summary.confidence == pytest.approx(0.5)
    assert summary.retention_days == 90
    expected_ids = [f"ev_{i}" for i in range(50)]
    assert summary.source_event_ids == expected_ids
    assert all(r.archived_at == now and r.superseded_by == summary.id for r in (r1, r2, r3))


@pytest.mark.asyncio
async def test_p2_c2_compact_low_value_never_merges_single_value_slots() -> None:
    now = datetime(2026, 11, 29, 12, 0, tzinfo=UTC)
    old_created = now - timedelta(days=365)

    rows = [
        _row("m1", slot="lives_in", value="北京", text="用户住在 北京", confidence=0.5, created_at=old_created),
        _row("m2", slot="lives_in", value="上海", text="用户住在 上海", confidence=0.5, created_at=old_created),
        _row("m3", slot="lives_in", value="广州", text="用户住在 广州", confidence=0.5, created_at=old_created),
    ]
    session = _FakeSession(rows)
    svc = MemoryService(session, embedder=False, reranker=False)
    res = await svc.compact_low_value(now=now, min_age_days=60, importance_floor=0.5, min_group=3)

    assert res == {"groups": 0, "archived": 0}
    assert session.added == []
    assert all(r.archived_at is None for r in rows)


# ------------------------------------------------------------------ P2-C3


def test_p2_c3_render_evidence_routes_single_value_conflict_to_conflict_group() -> None:
    hits = [
        _hit("m_bj", "用户住在 北京", confidence=0.95, fact_slot="lives_in"),
        _hit("m_sh", "用户住在 上海", confidence=0.95, fact_slot="lives_in"),
        _hit("m_pet", "用户养了 猫", confidence=0.95, fact_slot="has_pet"),
    ]
    conflict_ids = find_conflicting_hit_ids(hits)
    assert conflict_ids == {"m_bj", "m_sh"}
    assert evidence_group(hits[0], conflicting_ids=conflict_ids) == "conflict"
    assert evidence_group(hits[2], conflicting_ids=conflict_ids) == "mention"

    rendered = render_evidence(hits)
    assert "记录存在矛盾（需要时向对方确认）：" in rendered
    mention_block = rendered.split("记得的事：")[1].split("\n\n")[0]
    conflict_block = rendered.split("记录存在矛盾（需要时向对方确认）：")[1].split("\n\n")[0]
    assert "用户养了 猫" in mention_block
    assert "用户住在 北京" not in mention_block
    assert "用户住在 上海" not in mention_block
    assert "用户住在 北京" in conflict_block
    assert "用户住在 上海" in conflict_block


def test_p2_c3_render_evidence_routes_opposite_preference_conflict_without_fact_slot() -> None:
    hits = [
        _hit("m_like", "用户喜欢 咖啡", confidence=0.9),
        _hit("m_dislike", "用户不喜欢 咖啡", confidence=0.6),
    ]
    rendered = render_evidence(hits)
    assert "记录存在矛盾（需要时向对方确认）：" in rendered
    assert "记得的事：" not in rendered
    assert "熟悉的线索（可以影响回应方式）：" not in rendered
    assert "用户喜欢 咖啡" in rendered
    assert "用户不喜欢 咖啡" in rendered


# ------------------------------------------------------------------ P2-C4


def test_p2_c4_historical_single_value_does_not_trigger_conflict() -> None:
    past = datetime.now(UTC) - timedelta(days=5)
    hits = [
        _hit("m_now", "用户住在 上海", confidence=0.95, valid_until=None, fact_slot="lives_in"),
        _hit("m_old", "用户住在 北京", confidence=0.95, valid_until=past, fact_slot="lives_in"),
    ]
    assert find_conflicting_hit_ids(hits) == set()
    rendered = render_evidence(hits)
    assert "记录存在矛盾" not in rendered
    assert "记得的事：\n- 用户住在 上海" in rendered
    assert "以前的情况（不代表现在）：\n- 用户住在 北京" in rendered


def test_p2_c4_episode_and_model_inference_ignored_in_conflict_detection() -> None:
    hits = [
        _hit("m_now", "用户住在 上海", confidence=0.95, origin=Origin.user_statement),
        _hit("m_inf", "用户住在 北京", confidence=0.95, origin=Origin.model_inference),
        _hit("m_ep", "用户住在 广州", confidence=0.95, kind="episode"),
    ]
    assert find_conflicting_hit_ids(hits) == set()


# ------------------------------------------------------------------ P2-C5


def test_p2_c5_detect_conflicts_in_rows_deterministic_and_filtered() -> None:
    now = datetime(2026, 11, 29, 12, 0, tzinfo=UTC)
    rows = [
        # 真实单值冲突
        _row("mem_a", slot="lives_in", value="北京", text="用户住在 北京", created_at=datetime(2026, 11, 1, 10, 0, tzinfo=UTC)),
        _row("mem_b", slot="lives_in", value="上海", text="用户住在 上海", created_at=datetime(2026, 11, 10, 10, 0, tzinfo=UTC)),
        # 真实偏好冲突
        _row("mem_like", slot="likes", value="香菜", text="用户喜欢 香菜", created_at=datetime(2026, 11, 2, 10, 0, tzinfo=UTC)),
        _row("mem_dislike", slot="dislikes", value=" 香菜 ", text="用户不喜欢 香菜", created_at=datetime(2026, 11, 3, 10, 0, tzinfo=UTC)),
        # 干扰项：已撤回
        _row("mem_ret1", slot="works_at", value="甲公司", text="用户在 甲公司 工作/学习"),
        _row("mem_ret2", slot="works_at", value="乙公司", text="用户在 乙公司 工作/学习", retracted=True),
        # 干扰项：已过期
        _row("mem_exp1", slot="name", value="阿澄", text="用户的名字是 阿澄"),
        _row("mem_exp2", slot="name", value="小澄", text="用户的名字是 小澄", valid_until=now - timedelta(seconds=1)),
        # 干扰项：已归档
        _row("mem_arc1", slot="health", value="良好", text="用户的健康情况：良好"),
        _row("mem_arc2", slot="health", value="过敏", text="用户的健康情况：过敏", archived_at=now - timedelta(hours=1)),
        # 干扰项：同值规范化相同
        _row("mem_dup1", slot="birthday", value="5月1日", text="用户的生日：5月1日"),
        _row("mem_dup2", slot="birthday", value="  5月1日 ", text="用户的生日：5月1日"),
    ]

    conflicts = detect_conflicts_in_rows(rows, now=now)
    assert [c["conflict_id"] for c in conflicts] == [
        "opposite_preference:香菜:subject_private",
        "single_value:lives_in:subject_private",
    ]

    sv = conflicts[1]
    assert sv["kind"] == "single_value_slot"
    assert sv["slot"] == "lives_in"
    assert sv["visibility"] == "subject_private"
    assert sv["reason"] == "同一单值槽位存在多条现行不同陈述"
    assert [item["memory_id"] for item in sv["items"]] == ["mem_a", "mem_b"]
    assert set(sv["items"][0].keys()) == {
        "memory_id", "text", "value", "origin", "confidence", "created_at", "source_event_ids",
    }
    assert sv["items"][0]["created_at"] == "2026-11-01T10:00:00Z"


@pytest.mark.asyncio
async def test_p2_c5_scan_subject_conflicts_respects_open_purge() -> None:
    session = _FakeSession([
        _row("mem_a", slot="lives_in", value="北京", text="用户住在 北京"),
        _row("mem_b", slot="lives_in", value="上海", text="用户住在 上海"),
    ])
    with patch("ling.domains.memory.conflicts.has_open_purge", new=AsyncMock(return_value=True)):
        assert await scan_subject_conflicts(session, subject_id="subj_1") == []


# ------------------------------------------------------------------ P2-C6


def test_p2_c6_resolve_request_validation() -> None:
    # 多余字段必须拒绝
    with pytest.raises(ValidationError):
        MemoryConflictResolveRequest(
            action="keep_one",
            keep_memory_id="mem_a",
            target_memory_ids=["mem_a", "mem_b"],
            unexpected="boom",
        )
    # keep_one 缺 keep_memory_id 必须拒绝
    with pytest.raises(ValidationError):
        MemoryConflictResolveRequest(
            action="keep_one",
            target_memory_ids=["mem_a", "mem_b"],
        )
    # mark_historical 的 keep_memory_id 不在 target_memory_ids 必须拒绝
    with pytest.raises(ValidationError):
        MemoryConflictResolveRequest(
            action="mark_historical",
            keep_memory_id="mem_c",
            target_memory_ids=["mem_a", "mem_b"],
        )
    # 空 target_memory_ids 必须拒绝
    with pytest.raises(ValidationError):
        MemoryConflictResolveRequest(
            action="retract_all",
            target_memory_ids=[],
        )
    # retract_all 允许省略 keep_memory_id
    req = MemoryConflictResolveRequest(
        action="retract_all",
        target_memory_ids=["mem_a", "mem_b"],
    )
    assert req.keep_memory_id is None


@pytest.mark.asyncio
async def test_p2_c6_resolve_conflict_actions_and_ownership() -> None:
    now = datetime(2026, 11, 29, 12, 0, tzinfo=UTC)

    # 1) keep_one
    r_a = _row("mem_a", value="北京")
    r_b = _row("mem_b", value="上海")
    session = _FakeSession([r_a, r_b])
    with patch("ling.domains.memory.conflicts.has_open_purge", new=AsyncMock(return_value=False)):
        res = await resolve_conflict(
            session, subject_id="subj_1", action="keep_one",
            target_memory_ids=["mem_a", "mem_b"], keep_memory_id="mem_b",
            reason="以最新陈述为准", now=now,
        )
    assert res["updated_count"] == 1
    assert r_b.retracted is False
    assert r_a.retracted is True
    assert r_a.retract_reason == "以最新陈述为准"
    assert r_a.superseded_by == "mem_b"

    # 2) mark_historical
    r_c = _row("mem_c", value="北京")
    r_d = _row("mem_d", value="上海")
    session2 = _FakeSession([r_c, r_d])
    with patch("ling.domains.memory.conflicts.has_open_purge", new=AsyncMock(return_value=False)):
        res2 = await resolve_conflict(
            session2, subject_id="subj_1", action="mark_historical",
            target_memory_ids=["mem_c", "mem_d"], keep_memory_id="mem_d",
            now=now,
        )
    assert res2["updated_count"] == 1
    assert r_d.valid_until is None and r_d.fact_phase == "current"
    assert r_c.valid_until == now
    assert r_c.fact_phase == "historical"
    assert r_c.superseded_by == "mem_d"

    # 3) retract_all
    r_e = _row("mem_e", value="北京")
    r_f = _row("mem_f", value="上海")
    session3 = _FakeSession([r_e, r_f])
    with patch("ling.domains.memory.conflicts.has_open_purge", new=AsyncMock(return_value=False)):
        res3 = await resolve_conflict(
            session3, subject_id="subj_1", action="retract_all",
            target_memory_ids=["mem_e", "mem_f"], reason="都不准确", now=now,
        )
    assert res3["updated_count"] == 2
    assert r_e.retracted is True and r_f.retracted is True
    assert r_e.retract_reason == "都不准确" and r_f.retract_reason == "都不准确"

    # 4) 跨主体/不存在 ID 必须抛 ConflictNotFoundError 且不修改行
    r_g = _row("mem_g", value="北京")
    session4 = _FakeSession([r_g])
    with (
        patch("ling.domains.memory.conflicts.has_open_purge", new=AsyncMock(return_value=False)),
        pytest.raises(ConflictNotFoundError),
    ):
        await resolve_conflict(
            session4, subject_id="subj_1", action="retract_all",
            target_memory_ids=["mem_g", "mem_other_subject"], now=now,
        )
    assert r_g.retracted is False


@pytest.mark.parametrize("slot", [None, "works_at"])
@pytest.mark.parametrize("activity", ["工作", "上班", "学习", "上学", "读书"])
def test_activity_labels_keep_the_workplace_as_the_conflict_key(slot, activity):
    legacy = _hit("old", "用户在 松影学院 工作/学习", fact_slot=slot)
    same = _hit("same", f"用户在 松影学院 {activity}", fact_slot=slot)
    other = _hit("other", f"用户在 听潮书院 {activity}", fact_slot=slot)
    assert find_conflicting_hit_ids([legacy, same]) == set()
    assert find_conflicting_hit_ids([legacy, other]) == {"old", "other"}
    assert find_conflicting_hit_ids([same, other]) == {"same", "other"}


def test_activity_in_free_prose_is_not_a_workplace_assertion():
    assert not find_conflicting_hit_ids([
        _hit("prose", "用户在认真工作"), _hit("job", "用户在 松影学院 工作/学习"),
    ])
