"""日程预期、察觉提醒和实际查看各自独立。"""

from datetime import UTC, datetime, timedelta

import pytest

from ling.domains.device_attention import device_options, inherit_attention, plan_attention
from ling.kernel.phone_attention import parse_choice


@pytest.mark.parametrize(("plan", "can_open"), [
    (None, ("phone", "computer")),
    ({"phone": {"available": False}}, ()),
    ({"phone": {"in_use": True, "available": False, "notices": True}}, ()),
    ({"computer": {"in_use": True, "available": True, "notices": False}}, ()),
    ({"computer": {"available": True, "notices": None}}, ("computer",)),
    ({"computer": {"available": False}, "phone": {"available": True}}, ("phone",)),
    ({"phone": {"available": False, "notices": True},
      "computer": {"available": True, "notices": False}}, ("computer",)),
    ({"phone": {"available": True}, "computer": {"available": True}}, ("phone", "computer")),
])
def test_perception_and_opening_can_use_different_devices(plan, can_open):
    assert device_options(plan_attention(plan)) == can_open


def test_continuation_does_not_need_a_second_alert_or_override_a_presentation():
    parent = plan_attention({
        "importance": "给同学看成片", "stop": "讲完一段",
        "computer": {"in_use": True, "available": False, "notices": False, "purpose": "投屏"},
    })
    assert device_options(parent, continuing=True) == ()
    child = inherit_attention(parent, {"computer": {"available": True, "in_use": False}, "stop": None})
    assert child == {
        "importance": "给同学看成片", "stop": None,
        "computer": {"in_use": False, "available": True, "notices": False},
    }
    assert device_options(child) == ()
    assert device_options(child, continuing=True) == ("computer",)
    assert parent["computer"]["purpose"] == "投屏"


@pytest.mark.parametrize("action", [
    {"action": "look", "index": 1, "device": "phone"},
    {"action": "look", "index": 1, "device": "computer", "reply": True},
    {"action": "skip", "index": True},
    {"action": "later", "at": "2027-02-03T00:00:00+00:00"},
    {"action": "later", "at": "2027-02-03T01:00:00"},
    {"action": "later", "minutes": 10},
    {"action": "leave", "interval": 5},
])
def test_no_unavailable_device_unknown_effect_or_fixed_delay(action):
    now = datetime(2027, 2, 3, tzinfo=UTC)
    assert parse_choice(action, count=1, options=("computer",), now=now).status == "invalid"
    when = now + timedelta(seconds=371)
    result = parse_choice({"action": "later", "at": when.isoformat()}, count=1, options=("computer",), now=now)
    assert result.status == "later" and result.revisit == when
