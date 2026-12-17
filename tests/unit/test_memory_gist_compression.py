"""Regression cases from synthetic private conversations, including near copies."""

from __future__ import annotations

import pytest

from ling.domains.memory.gist_proposal import compact_part, needs_compaction, validate_proposal


def event(text: str, *, single: bool = True) -> dict:
    gist = {"text": text, "refs": ["a"]}
    return {"events": [{
        "title": {"text": "第一次仰漂", "refs": ["a"]}, "previous": None,
        "gist": gist if single else [gist], "detail": None,
    }]}


POOL = "倒是有件事挺想跟你显摆。我今天终于敢松开池边，两只耳朵都泡在水里，自己仰着漂起来了。"
COPY = "对方今天终于敢松开池边，两只耳朵都泡进水里，自己仰着漂了起来。"
IMPRESSION = "对方克服了害怕，第一次不扶着池沿仰漂。"


def test_single_statement_preserves_old_checks_and_multiple_drafts() -> None:
    for single in (True, False):
        prepared = validate_proposal(event(IMPRESSION, single=single), {"a": POOL}, set())
        assert [p.text for p in prepared.events[0].gist] == [IMPRESSION]
        assert not needs_compaction(prepared.events[0], {"a": POOL})
        with pytest.raises(ValueError, match="copied source"):
            validate_proposal(event(POOL, single=single), {"a": POOL}, set())
        with pytest.raises(ValueError, match="unknown source"):
            validate_proposal(event(IMPRESSION, single=single), {"b": POOL}, set())


def test_pronoun_swap_is_not_enough_to_become_a_recollection() -> None:
    for text in (COPY, "今天终于敢松开池边，两只耳朵都泡在水里。"):
        data = event(text, single=False)
        prepared = validate_proposal(data, {"a": POOL}, set(), before_compaction=True)
        assert needs_compaction(prepared.events[0], {"a": POOL})
    good = event(IMPRESSION, single=False)
    good["events"][0]["detail"] = {"text": COPY, "refs": ["a"]}
    visible = validate_proposal(good, {"a": POOL}, set())
    assert visible.events[0].detail is None


def test_compaction_must_keep_the_sources_used_to_produce_it() -> None:
    sources = {
        "a": "你问我什么时候能碰楼下那架真钢琴。",
        "b": "旧规矩作废，这学期给旁听生用的就每周四晚上七点一刻到八点。",
        "c": "我是旁听生，以后再约楼下练琴的时候帮我记着。",
    }
    compact = {"回忆": "楼下真钢琴这学期给旁听生的时间改了，和对方商量练琴要留意。", "依据": ["b", "c"]}
    part = compact_part(compact, set(sources))
    assert part and set(part.refs) == set(sources)
    data = {"events": [{
        "previous": None, "title": {"text": "楼下的琴房", "refs": ["a", "b"]},
        "gist": [part.model_dump()], "detail": None,
        "time_window": {"source": "b", "request": "c", "value": "每周四晚上七点一刻到八点"},
    }]}
    assert validate_proposal(data, sources, set()).events[0].time_window is not None
    with pytest.raises(ValueError):
        compact_part({**compact, "依据": ["z"]}, set(sources))


@pytest.mark.parametrize("value", ["八点", "周二8时", "下午三点整"])
def test_even_a_short_clock_window_cannot_appear_in_the_title_or_gist(value: str) -> None:
    sources = {"a": f"帮我记着以后这边从{value}才开始开放。"}
    data = event(f"对方提醒泳池{value}开门。", single=False)
    item = data["events"][0]
    item["time_window"] = {"value": value, "source": "a", "request": "a"}
    prepared = validate_proposal(data, sources, set(), before_compaction=True)
    assert needs_compaction(prepared.events[0], sources)
    item["title"]["text"] = f"泳池{value}开门"
    with pytest.raises(ValueError, match="title"):
        validate_proposal(data, sources, set(), before_compaction=True)
