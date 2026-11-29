from dataclasses import replace
from types import SimpleNamespace
from unittest.mock import patch

import pytest

from ling.domains.memory.conflicts import detect_conflicts_in_rows, scan_subject_conflicts
from ling.domains.memory.extract import SLOT_TEMPLATES
from ling.domains.memory.self_healing import apply_auto_heal, detect_conflict_resolution
from ling.infra.models import MemoryRow, Subject


def _row(memory_id, slot, value, *, subject_id="subject-a"):
    return dict(
        id=memory_id, subject_id=subject_id, kind="assertion", slot=slot, value=value,
        text=SLOT_TEMPLATES[slot].format(value), visibility="subject_private", origin="user_statement",
    )


@pytest.fixture
def clusters():
    rows = [
        _row("beijing", "lives_in", "北京"), _row("shanghai", "lives_in", "上海"),
        _row("old-name", "name", "小李"), _row("new-name", "name", "小陈"),
        _row("like", "likes", "咖啡"), _row("dislike", "dislikes", "咖啡"),
    ]
    return detect_conflicts_in_rows([SimpleNamespace(**row) for row in rows])


@pytest.mark.parametrize(("statement", "kind", "keep", "targets"), [
    ("现在住上海", "mark_historical", "shanghai", {"beijing", "shanghai"}),
    ("对，我现在住上海，北京是以前。", "mark_historical", "shanghai", {"beijing", "shanghai"}),
    ("早就搬去上海了，北京是以前", "mark_historical", "shanghai", {"beijing", "shanghai"}),
    ("北京是以前，我现在住上海", "mark_historical", "shanghai", {"beijing", "shanghai"}),
    ("已经搬去了北京", "mark_historical", "beijing", {"beijing", "shanghai"}),
    ("改叫小陈了", "mark_historical", "new-name", {"old-name", "new-name"}),
    ("其实还是喜欢咖啡", "keep_one", "like", {"like", "dislike"}),
    ("现在确实不喜欢咖啡了", "keep_one", "dislike", {"like", "dislike"}),
])
def test_explicit_confirmation_selects_the_matching_memory(clusters, statement, kind, keep, targets):
    [action] = detect_conflict_resolution(statement, clusters, evidence_turn_id="turn-a")
    assert (action.action, action.keep_memory_id, action.evidence_turn_id) == (kind, keep, "turn-a")
    assert set(action.target_memory_ids) == targets
    assert action.conflict_id == next(cluster["conflict_id"] for cluster in clusters if {
        item["memory_id"] for item in cluster["items"]
    } == targets)


@pytest.mark.parametrize(("clear", "ambiguous"), [
    ("我现在住上海", "我朋友现在住上海"),
    ("我现在住上海", "我同事说他现在住上海"),
    ("我现在住上海", "上海和北京都不错"),
    ("我现在住上海", "我现在住上海也住北京"),
    ("我现在住上海", "我现在住上海，北京也住"),
    ("我现在住上海", "现在不住上海"),
    ("我现在住上海", "住上海！"),
    ("我现在住上海", "搬去上海！"),
    ("我现在住上海", "我现在可能住上海"),
    ("我现在住上海", "我现在住上海吗？"),
    ("我现在住上海", "我现在住上海市"),
    ("我现在住上海", "‘我现在住上海’"),
    ("我现在住上海", "我现在住上海才怪"),
    ("我现在住上海，北京是以前", "我现在住上海，上海是以前"),
    ("改叫小陈了", "我同事改叫小陈了"),
    ("我叫小陈", "叫小陈。"),
    ("改叫小陈了", "改叫小陈。"),
    ("其实还是喜欢咖啡", "他说其实还是喜欢咖啡"),
    ("其实还是喜欢咖啡", "她说我现在喜欢咖啡"),
    ("其实还是喜欢咖啡", "可能喜欢咖啡，说不清"),
    ("其实还是喜欢咖啡", "我既喜欢咖啡又不喜欢咖啡"),
    ("现在确实不喜欢咖啡了", "现在确实不喜欢咖啡了，但是也喜欢咖啡"),
    ("现在确实不喜欢咖啡了", "现在确实不喜欢咖啡豆了"),
])
def test_uncertain_third_party_or_dual_claims_never_heal(clusters, clear, ambiguous):
    assert detect_conflict_resolution(clear, clusters)
    assert detect_conflict_resolution(ambiguous, clusters) == []


def test_same_confirmation_matching_two_audiences_is_ambiguous(clusters):
    residence = next(cluster for cluster in clusters if cluster["slot"] == "lives_in")
    shared = {**residence, "conflict_id": "another-audience", "visibility": "group_scope"}
    assert detect_conflict_resolution("现在住上海", [residence])
    assert detect_conflict_resolution("现在住上海", [residence, shared]) == []


async def test_apply_auto_heal_persists_only_current_same_subject_actions(postgres_session_factory):
    async with postgres_session_factory.begin() as session:
        session.add_all([Subject(id="subject-a"), Subject(id="subject-b")])
        session.add_all([MemoryRow(**row) for row in (
            _row("beijing", "lives_in", "北京"), _row("shanghai", "lives_in", "上海"),
            _row("like", "likes", "咖啡"), _row("dislike", "dislikes", "咖啡"),
            _row("other-beijing", "lives_in", "北京", subject_id="subject-b"),
            _row("other-shanghai", "lives_in", "上海", subject_id="subject-b"),
        )])

    with patch("ling.domains.memory.self_healing.audit_event") as audit:
        async with postgres_session_factory.begin() as session:
            current = await scan_subject_conflicts(session, subject_id="subject-a")
            [residence] = detect_conflict_resolution("现在住上海", current, evidence_turn_id="turn-a")
            [preference] = detect_conflict_resolution("确实不喜欢咖啡了", current)
            foreign = replace(residence, keep_memory_id="other-shanghai", target_memory_ids=["other-shanghai", "beijing"])
            assert await apply_auto_heal(session, subject_id="subject-a", actions=[foreign]) == 0
            assert await apply_auto_heal(session, subject_id="subject-b", actions=[residence]) == 0
            assert audit.call_count == 0
            assert await apply_auto_heal(session, subject_id="subject-a", actions=[residence, preference]) == 2

        async with postgres_session_factory.begin() as session:
            assert await apply_auto_heal(session, subject_id="subject-a", actions=[residence, preference]) == 0
            beijing, shanghai, like, dislike, other = [await session.get(MemoryRow, memory_id) for memory_id in (
                "beijing", "shanghai", "like", "dislike", "other-beijing",
            )]
            assert (beijing.fact_phase, beijing.superseded_by, beijing.retracted) == ("historical", "shanghai", False)
            assert beijing.valid_until is not None and shanghai.valid_until is None
            assert (like.retracted, like.superseded_by, dislike.retracted) == (True, "dislike", False)
            assert other.fact_phase == "current" and other.valid_until is None

        assert [(call.args[0], call.kwargs["reason_code"]) for call in audit.call_args_list] == [
            ("memory.conflict.auto_healed", "mark_historical"), ("memory.conflict.auto_healed", "keep_one"),
        ]
        assert audit.call_args_list[0].kwargs["attributes"] == {"updated_count": 1, "evidence_turn_id": "turn-a"}
