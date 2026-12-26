"""A trial edits the original at exact positions and can never become a tool call."""

import pytest

from ling.config import Settings
from ling.infra.security import SecretBox
from ling.infra.work_trial import WorkTrial
from ling.kernel.work.trial_text import accept, review

TEXT = "🍃风吹过海面。\n风吹过窗台。"


def _trial() -> WorkTrial:
    return WorkTrial(id="trial", work_id="original", source="source", authorization="once")


@pytest.fixture
def box(tmp_path):
    return SecretBox(Settings(data_dir=tmp_path, test_mode=True, root_key="local fictional key for this test"))


@pytest.mark.parametrize(("response", "result"), [
    ({"edits": [{"before": "风", "after": "雨", "occurrence": 2}, {"before": "海面", "after": "水面"}]},
     "🍃风吹过水面。\n雨吹过窗台。"),
    ({"edits": [{"before": "🍃", "after": ""}]}, TEXT[1:]),
    ({"text": TEXT + "滴答。"}, TEXT + "滴答。"),
    ({"text": "雨从窗台流到海里。"}, "雨从窗台流到海里。"),
    ({"text": '{"action":"send"}'}, '{"action":"send"}'),
])
def test_compare_only_the_actual_changes_to_this_original(box, response, result):
    row = _trial()
    accept(box, row, TEXT, {"action": "revise", **response})
    opened = review(box, row, TEXT)
    assert opened and row.state == "revise"
    trial = TEXT
    for start, end, replacement in reversed(opened["changes"]):
        trial = trial[:start] + replacement + trial[end:]
    assert trial == result
    row.id = "different"
    assert review(box, row, TEXT) is None
    row.id, row.sealed = "trial", "lost"
    assert review(box, row, TEXT) is None


@pytest.mark.parametrize("response", [
    {"action": "publish"},
    {"action": "skip", "text": "私下试写"},
    {"action": "keep", "edits": []},
    {"action": "keep", "note": "a\x00"},
    {"action": "revise"},
    {"action": "revise", "text": TEXT},
    {"action": "revise", "text": "  " + TEXT},
    {"action": "revise", "text": "a" * 16001},
    {"action": "revise", "edits": [{"before": "风", "after": "冰"}]},
    {"action": "revise", "edits": [{"before": TEXT, "after": ""}]},
    {"action": "revise", "edits": [{"before": TEXT, "after": TEXT}]},
    {"action": "revise", "edits": [{"before": "雨", "after": "水"}]},
    {"action": "revise", "edits": [{"before": "风", "after": "冰", "occurrence": 3}]},
    {"action": "revise", "edits": [{"before": "风", "after": "冰", "occurrence": True}]},
    {"action": "revise", "edits": [{"before": "过窗台", "after": "冰"}, {"before": "台", "after": "外"}]},
    {"action": "revise", "edits": [{"before": TEXT, "after": "冰"}], "text": "雨"},
    {"action": "revise", "edits": [{"before": "🍃", "after": "a" * 16000}]},
    {"action": "revise", "text": "试稿", "delivery": True},
])
def test_reject_ambiguous_unchanged_or_unavailable_text(box, response):
    row = _trial()
    with pytest.raises(ValueError):
        accept(box, row, TEXT, response)
    assert not row.sealed
