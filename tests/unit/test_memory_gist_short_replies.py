"""A brief remark can be the entire quotation, even below any long-span threshold."""

from __future__ import annotations

import pytest

from ling.domains.memory.gist_proposal import needs_compaction, validate_proposal

RAW = "我怕打雷。"
TITLE = "雷雨天的心情"
GIST = "听见雷声会让对方紧张。"


def draft(title: str = TITLE, gist: str = GIST) -> dict:
    return {"events": [{
        "title": {"text": title, "refs": ["a"]},
        "gist": [{"text": gist, "refs": ["a"]}], "previous": None, "detail": None,
    }]}


@pytest.mark.parametrize("raw, text", [
    (RAW, "我 怕 打 雷！"),
    (RAW, "我怕打雷这件事"),
    (RAW, "关于我怕打雷的话题"),
    ("不要催我", "关于不要催我"),
    ("不要催我", "她交代“不要催我”。"),
    ("不要催我", "他说「不要催我」。"),
    ("I ran!", "Ｉ ＲＡＮ"),
    ("不行", "不行。"),
])
def test_short_whole_utterances_do_not_become_headlines_or_summaries(raw: str, text: str) -> None:
    sources = {"a": raw}
    for item in (draft(title=text), draft(gist=text)):
        with pytest.raises(ValueError, match="copied"):
            validate_proposal(item, sources, set())
    prepared = validate_proposal(draft(gist=text), sources, set(), before_compaction=True)
    assert needs_compaction(prepared.events[0], sources)


def test_short_names_and_essential_numbers_can_still_appear_in_a_paraphrase() -> None:
    for raw, title, description in (
        ("小满", "关于小满的称呼", "对方希望我叫她小满。"),
        ("M12", "入场编号", "对方托记的入场号是 M12。"),
        (RAW, TITLE, GIST),
    ):
        result = validate_proposal(draft(title, description), {"a": raw}, set())
        assert not needs_compaction(result.events[0], {"a": raw})


def test_detail_and_short_term_topic_are_checked_independently() -> None:
    data = draft()
    data["events"][0]["detail"] = {"text": "我怕打雷", "refs": ["a"]}
    result = validate_proposal(data, {"a": RAW}, set())
    assert result.events[0].detail is None
    assert result.events[0].gist[0].text == GIST
    data["recent"] = {"topic": {"text": "我怕打雷", "refs": ["a"]}, "open_questions": []}
    with pytest.raises(ValueError, match="copied"):
        validate_proposal(data, {"a": RAW}, set())


@pytest.mark.parametrize("raw, copy", [
    ("别问", "别问。"),
    ("不行", "她说‘不行’。"),
    ("没去", "对方说没去。"),
    ("不来", "她答：「不来」"),
    ("No", "They said 'No'."),
    ("合唱我没去。", "合唱她没去"),
])
@pytest.mark.parametrize("source", ["a", "b"])
def test_an_intact_reply_cannot_be_laundered_by_changing_the_reference(raw, copy, source) -> None:
    inputs = {source: raw, "b" if source == "a" else "a": "容我再想想。"}
    for value in (draft(title=copy), draft(gist=copy)):
        with pytest.raises(ValueError, match="copied"):
            validate_proposal(value, inputs, set())
    data = draft()
    data["events"][0]["detail"] = {"text": copy, "refs": ["a"]}
    assert validate_proposal(data, inputs, set()).events[0].detail is None
    data["recent"] = {
        "topic": {"text": "天气与心情", "refs": ["a"]},
        "open_questions": [{"text": copy, "refs": ["a"]}],
    }
    with pytest.raises(ValueError, match="copied"):
        validate_proposal(data, inputs, set())


def test_joining_visible_fields_or_two_utterances_cannot_restore_the_source() -> None:
    inputs = {"a": "合唱我没去。", "b": "别问", "c": "原因呢"}
    split = draft(title="合唱", gist="我没去。")
    with pytest.raises(ValueError, match="copied"):
        validate_proposal(split, inputs, set())
    together = draft(gist="别问，原因呢？")
    together["events"][0]["gist"][0]["refs"] = ["b", "c"]
    with pytest.raises(ValueError, match="copied"):
        validate_proposal(together, inputs, set())
    recent = {"topic": {"text": "合唱", "refs": ["a"]}, "open_questions": [{"text": "我没去", "refs": ["a"]}]}
    with pytest.raises(ValueError, match="copied"):
        validate_proposal({"events": [], "recent": recent}, inputs, set())
    good = draft(title="合唱团的安排", gist="最后缺席了演出。")
    good["events"][0]["gist"][0]["refs"] = ["d"]
    assert validate_proposal(good, {**inputs, "d": "演出那天没能到场"}, set()).events


def test_an_attributed_name_does_not_force_a_mechanical_refusal() -> None:
    inputs = {"a": "阿砚说她看了《灯塔落雪》，我只在门口等她。", "b": "认养卡上的编号请写 037，零不能丢。"}
    value = draft(title="《灯塔落雪》", gist="阿砚提到看过这部作品，对方在外面等她。")
    other = draft(title="认养卡的编号", gist="对方托我写认养卡时用 037。")
    for part in (other["events"][0]["title"], other["events"][0]["gist"][0]):
        part["refs"] = ["b"]
    value["events"].extend(other["events"])
    assert len(validate_proposal(value, inputs, set()).events) == 2
