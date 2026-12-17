"""Numbers in everyday measurements must be grounded, even across writing systems."""

from __future__ import annotations

import pytest

from ling.domains.memory.gist_proposal import compact_part, needs_compaction, validate_proposal


def topic(text: str) -> dict:
    return {"recent": {"topic": {"text": text, "refs": ["a"]}, "open_questions": []}, "events": []}


def test_alternative_widths_keep_the_shared_unit_and_their_exact_values() -> None:
    inputs = {"a": "桌面宽八十厘米，灯占十四厘米，剩下的给垫子，六十二和六十八厘米挑哪张？"}
    draft = topic("桌宽80厘米，灯座要留14厘米，垫子挑62或68厘米里能放下的。")
    draft["recent"]["open_questions"] = [{"text": "拿62厘米还是68厘米的？", "refs": ["a"]}]
    assert validate_proposal(draft, inputs, set()).recent is not None


@pytest.mark.parametrize(("source", "value"), [
    ("二点五公里", "2.5公里"),
    ("2.5公里", "二点五公里"),
    ("两点五公里", "二点五公里"),
    ("三点五厘米", "３．５厘米"),
    ("十二毫米", "12毫米"),
    ("一百零八米", "108米"),
    ("三千二百米", "3200米"),
    ("零点七五公斤", "0.75公斤"),
])
def test_measurements_are_not_clock_times(source: str, value: str) -> None:
    inputs = {"a": f"下次别记错了，这里每一份应该要算{source}，记得分开。"}
    text = f"内圈每格按{value}计算。"
    part = compact_part({"回忆": text, "依据": ["a"]}, {"a"})
    assert part
    draft = {"events": [{
        "title": {"text": "不同的换算", "refs": ["a"]},
        "previous": None, "gist": part.model_dump(), "detail": None,
    }]}
    prepared = validate_proposal(draft, inputs, set())
    assert not needs_compaction(prepared.events[0], inputs)


@pytest.mark.parametrize(("source", "claim"), [
    ("左右各八十厘米", "18厘米"),
    ("有80厘米的款式", "80米"),
    ("量过了是八十厘米", "80号"),
    ("我只说过二点五公里", "二点六公里"),
    ("起点两公里，终点五公里", "2.5公里"),
    ("起点2公里，终点5公里", "2.5公里"),
    ("原定2.5公里", "5公里"),
    ("试着跑了一百零八米", "18米"),
    ("编号是052", "52"),
    ("编号52", "052"),
    ("二十个队员", "20米"),
])
def test_unsupported_numbers_are_not_fixed_by_changing_format(source: str, claim: str) -> None:
    with pytest.raises(ValueError, match="unsupported number"):
        validate_proposal(topic(f"对方想选{claim}。"), {"a": source, "b": claim}, set())


@pytest.mark.parametrize("clock", ["二点五分", "凌晨两点", "下午三点半", "02:05", "十五分钟", "七点到八点"])
def test_measurement_and_clock_in_same_sentence_are_still_too_precise(clock: str) -> None:
    with pytest.raises(ValueError):
        compact_part({"回忆": f"约好{clock}跑两点五公里。", "依据": ["a"]}, {"a"})
