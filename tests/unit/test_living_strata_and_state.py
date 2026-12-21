from concurrent.futures import ThreadPoolExecutor
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from threading import Barrier

import pytest

from ling.domains.persona.living_state import (
    CurrentObsession,
    LivingPersonaState,
    LivingStateStore,
    apply_emotional_inertia,
    compute_social_battery,
    render_living_state_hint,
)
from ling.domains.proactive.unsent_drafts import UnsentDraft, UnsentDraftStore, consume_unsent_draft
from ling.domains.relationship.strata import (
    RelationshipMilestone,
    SharedSymbol,
    StrataStore,
    derive_stance,
    render_relational_context,
    select_symbols_for_context,
)

NOW = datetime(2026, 10, 12, 10, tzinfo=UTC)


def test_ls_c3_filters_activation_cooldown_subject_and_audience(tmp_path):
    store = StrataStore(tmp_path / "relationship_strata.json")
    symbol = SharedSymbol("private", "subject", "subject_private", "秘密暗梗", "暗语", 3, None, ["event"])
    for candidate in (
        symbol,
        replace(symbol, symbol_id="one-hit", hit_count=1),
        replace(symbol, symbol_id="recent", hit_count=100, last_used_at=NOW - timedelta(days=1)),
        replace(symbol, symbol_id="boundary", hit_count=100, last_used_at=NOW - timedelta(days=7)),
        replace(symbol, symbol_id="public", phrase="群内暗梗", visibility="group_scope",
                last_used_at=NOW - timedelta(days=10)),
        replace(symbol, subject_id="other", hit_count=100),
    ):
        store.upsert_symbol(candidate)
    store = StrataStore(store.path)
    kwargs = {"subject_id": "subject", "now": NOW}
    private = select_symbols_for_context(store, is_group=False, **kwargs)
    assert {item.symbol_id for item in private} == {"private", "public"}
    assert [item.symbol_id for item in select_symbols_for_context(store, is_group=True, **kwargs)] == ["public"]
    assert select_symbols_for_context(store, is_group=False, purge_open=True, **kwargs) == []
    assert len(select_symbols_for_context(store, is_group=False, limit=1, **kwargs)) == 1

    assert store.claim_symbols(private, now=NOW) == private
    assert store.claim_symbols(private, now=NOW) == []
    assert select_symbols_for_context(store, is_group=False, **kwargs) == []


def test_ls_c3_renders_only_audience_appropriate_milestone_and_symbol(tmp_path):
    store = StrataStore(tmp_path / "relationship_strata.json")
    milestone = RelationshipMilestone("one", "subject", "2026-10-10", "深夜长谈", "秘密", "subject_private", [])
    group_milestone = replace(milestone, milestone_id="two", date="2026-10-09", title="群内散步", visibility="group_scope")
    store.upsert_milestone(milestone)
    store.upsert_milestone(group_milestone)
    assert store.list_milestones("subject") == [milestone, group_milestone]
    private = SharedSymbol("one", "subject", "subject_private", "私聊暗梗", "懂的都懂", 2, None, [])
    public = replace(private, visibility="group_scope", phrase="群内暗梗")
    dm = render_relational_context("close", [private, public], store.list_milestones("subject"))
    group = render_relational_context("new", [private, public], store.list_milestones("subject"), is_group=True)
    assert "私聊暗梗" in dm and "深夜长谈" in dm
    assert "群内暗梗" in group and "群内散步" in group
    assert "私聊暗梗" not in group and "深夜长谈" not in group
    assert render_relational_context("new", [], []) == ""
    assert render_relational_context("deep_trust", [], []) == ""
    assert render_relational_context("close", [private, public], store.list_milestones("subject"), is_group=True) == group


@pytest.mark.parametrize(
    ("days", "turns", "milestones", "stance"),
    [(1, 100, 20, "new"), (2, 5, 0, "familiar"), (7, 15, 0, "familiar"),
     (7, 15, 1, "close"), (30, 49, 3, "close"), (30, 50, 3, "deep_trust")],
)
def test_stance_progression_requires_more_than_one_signal(days, turns, milestones, stance):
    assert derive_stance(days, turns, milestones) == stance


def test_ls_c4_emotion_blends_stimulus_and_decays_toward_baseline():
    state = LivingPersonaState("actor", valence=-0.8, arousal=0.9)
    quiet = apply_emotional_inertia(state, delta_valence=0, delta_arousal=0, elapsed_hours=0.1)
    stimulated = apply_emotional_inertia(state, delta_valence=0.3, delta_arousal=0.1, elapsed_hours=0.1)
    rested = apply_emotional_inertia(state, delta_valence=0, delta_arousal=0, elapsed_hours=6)
    assert state.valence < quiet.valence < stimulated.valence < 0
    assert quiet.arousal < stimulated.arousal
    assert rested.valence == pytest.approx(-0.3)
    assert rested.arousal == pytest.approx(0.6)
    assert state.valence == -0.8
    extreme = apply_emotional_inertia(state, delta_valence=20, delta_arousal=-20, elapsed_hours=0)
    assert (extreme.valence, extreme.arousal) == (1, 0)
    with pytest.raises(ValueError):
        apply_emotional_inertia(state, delta_valence=0, delta_arousal=0, elapsed_hours=1, half_life_hours=0)


def test_ls_c5_battery_hint_and_obsession_expiry_survive_round_trip(tmp_path):
    live = CurrentObsession("胶片摄影", (NOW - timedelta(days=1)).isoformat(), (NOW + timedelta(days=6)).isoformat(), 0.8)
    expired = replace(live, topic="过期沉迷", expires_at=NOW.isoformat())
    low = LivingPersonaState("actor", social_battery=0.2, current_obsessions=[expired, live])
    store = LivingStateStore(tmp_path / "living_state.json")
    store.save(low)
    restored = LivingStateStore(store.path).get("actor")
    assert restored == low
    assert store.get("different-actor") is None
    high = store.update("actor", social_battery=0.9)
    for state in (restored, high):
        assert "胶片摄影" in render_living_state_hint(state, now=NOW)
        assert "过期沉迷" not in render_living_state_hint(state, now=NOW)
    assert "社交电量偏低（来源不明）" in render_living_state_hint(restored, now=NOW)
    assert "社交电量偏低（来源不明）" not in render_living_state_hint(high, now=NOW)
    assert render_living_state_hint(LivingPersonaState("actor", social_battery=0.35), now=NOW) == ""

    daytime = compute_social_battery(local_hour=12, recent_turns_1h=0)
    assert daytime > compute_social_battery(local_hour=2, recent_turns_1h=0)
    assert daytime > compute_social_battery(local_hour=12, recent_turns_1h=8)
    assert daytime > compute_social_battery(local_hour=12, recent_turns_1h=0, current_activity="加班")
    assert 0 <= compute_social_battery(local_hour=2, recent_turns_1h=100) <= daytime <= 1


def test_ls_c6_draft_is_subject_scoped_latest_and_consumed_once(tmp_path):
    store = UnsentDraftStore(tmp_path / "unsent_drafts.json")
    draft = UnsentDraft("new", "subject", "还好吗？", "dnd", NOW - timedelta(hours=1), NOW + timedelta(hours=1))
    store.add_draft(draft, now=NOW)
    store.add_draft(replace(draft, draft_id="old", created_at=NOW - timedelta(hours=2)), now=NOW)
    store.add_draft(replace(draft, draft_id="expired", expires_at=NOW), now=NOW)
    assert store.list_drafts(subject_id="subject", now=NOW) == [draft]

    kwargs = {"subject_id": "subject", "now": NOW}
    assert consume_unsent_draft(store, is_group=True, **kwargs) is None
    assert consume_unsent_draft(store, is_group=False, purge_open=True, **kwargs) is None
    assert consume_unsent_draft(store, subject_id="another", is_group=False, now=NOW) is None
    used = consume_unsent_draft(store, is_group=False, **kwargs)
    assert used == replace(draft, selected_for_prompt=True)
    reopened = UnsentDraftStore(store.path)
    reopened.add_draft(draft, now=NOW)
    assert reopened.list_drafts(**kwargs, include_mentioned=True) == [used]
    assert consume_unsent_draft(reopened, is_group=False, **kwargs) is None
    assert reopened.list_drafts(subject_id="subject", now=draft.expires_at, include_mentioned=True) == []


def test_ls_c6_concurrent_consumers_have_exactly_one_winner(tmp_path):
    path = tmp_path / "unsent_drafts.json"
    draft = UnsentDraft("one", "subject", "记得吃饭", "limit", NOW, NOW + timedelta(hours=2))
    UnsentDraftStore(path).add_draft(draft, now=NOW)
    barrier = Barrier(2)

    def consume():
        barrier.wait(timeout=5)
        return consume_unsent_draft(UnsentDraftStore(path), subject_id="subject", is_group=False, now=NOW)

    with ThreadPoolExecutor(max_workers=2) as pool:
        first = pool.submit(consume)
        second = pool.submit(consume)
        results = [first.result(timeout=15), second.result(timeout=15)]
    assert results.count(None) == 1
    assert results.count(replace(draft, selected_for_prompt=True)) == 1
