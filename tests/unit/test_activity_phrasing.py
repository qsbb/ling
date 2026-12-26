"""The action clock and a witnessed body result support different statements."""

from datetime import UTC, datetime, timedelta

import pytest

from ling.domains.activity.service import ActivityService
from ling.domains.activity_phrasing import (
    displayed_evidence,
    observed_body_action,
    simulation_body_label,
    simulation_label,
    simulation_text,
)
from ling.infra.models import ActivityRow

AT = datetime(2030, 1, 7, 8, tzinfo=UTC)


def _row(choice, action, kind="meal"):
    return ActivityRow(
        actor_id="actor", kind=kind, origin="simulated", state="completed",
        schedule_segment_id="scheduled", source_event_ids=["schedule_choice:" + choice],
        started_at=AT, ended_at=AT + timedelta(minutes=20),
        simulation_action=action, simulation_observed_at=AT + timedelta(minutes=1),
        completion_evidence=f"kind=simulated_outcome;模拟生活中参与了「{action}」，未核实实际成果",
    )


@pytest.mark.parametrize(("kind", "outcome", "label", "past"), [
    ("drink", "done", "喝水", "喝了水"),
    ("eat", "partial", "进食（部分）", "吃了一部分"),
    ("sleep", "partial", None, None),
    ("eat", "unknown", None, None),
    ("drink", "blocked", None, None),
    ("other", "done", None, None),
])
def test_only_known_body_results_have_labels(kind, outcome, label, past):
    assert simulation_body_label(kind, outcome) == label
    assert observed_body_action(kind, outcome) == past
    if label:
        row = _row("body", label)
        view = ActivityService._view(row)
        assert simulation_label(row) == simulation_label(view) == label
        assert past in view.completion_evidence


def test_old_partial_and_untrusted_body_text_are_not_meal_completions():
    partial = _row("body", "进食（进行了部分）")
    assert simulation_label(partial) == "进食（部分）"
    assert "吃了一部分" in displayed_evidence(partial)[1]
    untrusted = _row("body", "预计饮水并吃完整份")
    assert simulation_label(untrusted) is None
    assert "吃完" not in displayed_evidence(untrusted)[1]
    partial.simulation_observed_at = None
    assert simulation_label(partial) is None


def test_preserve_original_titles_calendar_redaction_and_exact_authored_evidence():
    title = "读《预计明天有雨》"
    row = _row("simulate", title, "reading")
    assert "阅读已结束" in displayed_evidence(row)[1]
    assert row.simulation_action == title
    row.completion_evidence = "kind=simulated_outcome;我读到一句「预计明天有雨」"
    assert displayed_evidence(row)[1] == "我读到一句「预计明天有雨」"
    row.schedule_segment_id = None
    assert simulation_label(row) is None
    private = _row("simulate", "固定安排", "exercise")
    assert simulation_label(private) == "固定安排"
    assert "运动" not in simulation_text(private, ended=True)
    assert simulation_label(_row("simulate", "预计弹琴", "music")) == "音乐活动"
