import pytest

from ling.domains.memory.shared_events import Contribution, read_contribution


@pytest.mark.parametrize("place", [
    "中央地铁站", "角落里的红伞下", "1 号楼 203 室", "河畔路大桥（东侧）", "星" * 48,
    "见面咖啡馆", "文具集合店", "集合广场东门",
])
def test_location_is_the_part_between_when_and_meeting(place):
    assert read_contribution(f"改到周日在{place}集合。", linked=True) == Contribution("rescheduled", "周日", place)
    assert read_contribution(f"提议周六在{place}见面。", linked=False) == Contribution("proposed", "周六", place)


@pytest.mark.parametrize("message", [
    "改到周日在中央地铁站集合？", "改到周日在中央地铁站不见面。",
    "改到周日在广场集合还是在公园集合。", "改到周日在桥下见面或在咖啡店见面。", "改到周日在" + "甲" * 49 + "集合。",
])
def test_open_question_ambiguous_or_unrepresentable_revision_cannot_replace_a_place(message):
    assert read_contribution(message, linked=True) is None
