"""The lightweight notification fast path must not promote everyday compound words."""
import pytest

from ling.kernel.autonomy import _looks_urgent


@pytest.mark.parametrize("text", [
    "我快要画完了", "这段音乐节奏很快", "快画完了", "生日快乐", "中秋节快乐！", "快递到了", "这个快递柜在一楼",
    "不用急，不是紧急情况。", "不是紧急情况，明天再聊。",
])
def test_ordinary_phrases_do_not_wake_the_character(text: str) -> None:
    assert not _looks_urgent(text)


@pytest.mark.parametrize("text", [
    "紧急求助", "快帮我", "快！", "快来", "赶快递给我", "这不是紧急情况吗？",
    "生日快乐！另外，救命", "快递到了，帮我一下",
    "本来以为不是紧急情况，现在出事了", "我摔倒了，起不来",
])
def test_clear_urgency_in_the_same_message_still_wins(text: str) -> None:
    assert _looks_urgent(text)
