"""Do not let two different originals compete for a displayed group message ID."""

import pytest

from ling.kernel.context import _message_targets, message_id_token


def test_signed_group_ids_and_repeated_view_of_same_original():
    history = [("first", "-175"), ("second", "83001")]
    for order in (history, list(reversed(history))):
        marks, ids, current, quote = _message_targets(order, "907", history[0], group=True)
        assert marks == dict(history)
        assert ids == {"-175": "-175", "83001": "83001", "907": "907"}
        assert (current, quote) == ("907", "-175")


@pytest.mark.parametrize("via", ["history", "current", "quote"])
def test_collision_retires_all_conflicting_marks_and_only_those_marks(via):
    long_id = "opaque-provider-generated-identifier-1234"
    token = message_id_token(long_id)
    assert token != long_id and message_id_token(token) == token
    history = [("older", long_id), ("other", "110")]
    current = token if via == "current" else "111"
    quote = ("quoted", token) if via == "quote" else ("older", long_id)
    if via == "history":
        history.append(("different", token))
    marks, ids, now, cited = _message_targets(history, current, quote, group=True)
    assert (marks, cited) == ({"other": "110"}, None)
    assert now == (None if via == "current" else "111")
    assert token not in ids and ids["110"] == "110"


def test_reused_platform_id_cannot_choose_between_different_local_originals():
    assert _message_targets(
        [("first", "81"), ("second", "81")], None, ("second", "81"), group=True,
    ) == ({}, {}, None, None)
