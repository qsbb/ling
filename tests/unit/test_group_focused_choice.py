from dataclasses import replace
from types import SimpleNamespace

import pytest

from ling.config import Settings
from ling.domains.attention.focused import focused_mode, parse_focused_choice


@pytest.mark.parametrize(("output", "action", "target"), [
    ('{"action":"speak","focus":1}', "speak", "a"),
    ('{"action":"speak","focus":true}', "pass", None),
    ('{"action":"speak","focus":3}', "pass", None),
    ('{"action":"speak","focus":2}', "pass", None),
    ('{"action":"speak","focus":"a"}', "pass", None),
    ('{"action":"pass","focus":1}', "pass", None),
    ('{"action":"speak","message_id":"other_window"}', "pass", None),
])
def test_focus_uses_bounded_ephemeral_indexes(output, action, target):
    candidates = [
        SimpleNamespace(message_id="a", text="一起去过的店关了", sender_subject_id="甲"),
        SimpleNamespace(message_id="b", text="今晚开黑吗", sender_subject_id=None),
    ]
    selected = parse_focused_choice(output, candidates)
    assert (selected.action, selected.message_id) == (action, target)


def test_pilot_requires_an_explicit_trusted_onebot_group():
    window = SimpleNamespace(
        id="w1", actor_id="identity", trusted_instance_key=("onebot", "verified"),
        visibility="group_scope", channel="onebot", archived=False, contact_unavailable=False,
    )
    settings = Settings(database_url="postgresql://localhost/ling_test", actor_id="identity",
                        onebot_focused_group_windows=frozenset({"w1"}), onebot_focused_group_mode="shadow")
    assert focused_mode(settings, window) == "shadow"
    assert focused_mode(replace(settings, onebot_focused_group_windows=frozenset({"w2"})), window) == "off"
    assert focused_mode(replace(settings, onebot_focused_group_mode="on"), window) == "on"
    window.trusted_instance_key = None
    assert focused_mode(settings, window) == "off"
    window.trusted_instance_key = ("qqbot", "official")
    assert focused_mode(settings, window) == "off"
    window.trusted_instance_key = ("onebot", "verified")
    window.visibility = "subject_private"
    assert focused_mode(settings, window) == "off"
