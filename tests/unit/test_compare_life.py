"""Detect a lost answer even when the aggregate success rate is unchanged."""

import json

import pytest

from tests.simulation.compare_life import compare


def _save(folder, first, second, *, question="新工作", birthday="六月", reply="我在", group=()):
    folder.mkdir(exist_ok=True)
    data = {
        "days": 30, "persona": "reader", "mode": "scripted",
        "probes": {
            question: {"seen": first, "expected": ["邮局"]},
            "生日": {"seen": second, "expected": [birthday]},
            "同事在哪": {"seen": [], "expected": []},
        },
        "checks": {"group": {"day": 3, "seen": list(group)}},
        "reminder_day": 16, "archive_days": [], "nights": {"skipped": 30},
        "reunion_input": ["邮局"], "reply": reply,
    }
    (folder / "run.json").write_text(json.dumps(data), encoding="utf-8")


def test_comparison_reports_both_sides_of_a_tie_and_distinguishes_free_choices(tmp_path):
    left, right = tmp_path / "before", tmp_path / "after"
    _save(left, [], ["六月"])
    _save(right, ["邮局"], [])
    lines, review = compare(left, right)
    assert review and any("退步" in line and "生日" in line for line in lines)
    assert any("改善" in line and "新工作" in line for line in lines)
    _save(right, [], ["六月"], reply="在的")
    assert not compare(left, right)[1]
    _save(right, [], ["六月"], group=["邮局"])
    assert compare(left, right)[1]


def test_comparison_requires_equivalent_samples(tmp_path):
    left, right = tmp_path / "before", tmp_path / "after"
    _save(left, [], [])
    for changes in ({"question": "住址"}, {"birthday": "五月"}):
        _save(right, [], [], **changes)
        with pytest.raises(ValueError):
            compare(left, right)
    _save(right, [], [])
    (right / "another.json").write_bytes((right / "run.json").read_bytes())
    with pytest.raises(ValueError):
        compare(left, right)


def test_compare_distinguishes_a_proposal_from_the_actual_schedule_result(tmp_path):
    left, right = tmp_path / "before", tmp_path / "after"
    for folder, choice in ((left, "elapsed"), (right, "simulate")):
        _save(folder, [], [])
        path = folder / "run.json"
        report = json.loads(path.read_text(encoding="utf-8"))
        report.update(mode="live-solitude", actions=["simulate"], schedule={"choice": choice})
        path.write_text(json.dumps(report), encoding="utf-8")
    lines, review = compare(left, right)
    assert not review
    assert any("schedule" in line and "elapsed" in line and "simulate" in line for line in lines)
