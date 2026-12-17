"""Prevent direct dialogue fragments from masquerading as a coarse recollection."""

from __future__ import annotations

import pytest

from ling.domains.memory.gist_proposal import needs_compaction, validate_proposal


def _event(text: str, *, detail: str = "") -> dict:
    return {"events": [{
        "previous": None, "title": {"text": "学会一首歌", "refs": ["a"]},
        "gist": [{"text": text, "refs": ["a"]}],
        "detail": {"text": detail, "refs": ["a"]} if detail else None,
    }]}


@pytest.mark.parametrize(("source", "draft"), [
    ("隔壁排练时有人喊，再来一遍副歌！终于我也学会了。", "听到旁边喊“再来一遍副歌”，对方学会了歌。"),
    ("再来一遍副歌，再来一遍副歌。", "对方提过「再来一遍，副歌」。"),
    ("门外喊，再来一遍副歌！", '对方听见有人喊 "再来一遍副歌"。'),
    ("They kept shouting: sing it again!", "有人喊“Sing it again”。"),
])
def test_embedded_short_quote_needs_compression(source: str, draft: str) -> None:
    material = {"a": source}
    prepared = validate_proposal(_event(draft), material, set(), before_compaction=True)
    assert needs_compaction(prepared.events[0], material)
    with pytest.raises(ValueError, match="copied source"):
        validate_proposal(_event(draft), material, set())


def test_short_names_and_paraphrases_still_work() -> None:
    material = {"a": "邻居小满喊道，再来一遍副歌！最后我总算学会了。"}
    proposal = validate_proposal(_event("对方跟着“小满”练歌，总算会唱了。"), material, set())
    assert not needs_compaction(proposal.events[0], material)
    assert proposal.events[0].gist[0].refs == ["a"]


def test_optional_scene_cannot_smuggle_dialogue_back() -> None:
    material = {"a": "邻居小满喊道，再来一遍副歌！最后我总算学会了。"}
    event = _event("对方跟着邻居练会了歌。", detail="听见“再来一遍副歌”的喊声。")
    proposal = validate_proposal(event, material, set())
    assert proposal.events[0].detail is None
    assert proposal.events[0].gist[0].text == "对方跟着邻居练会了歌。"


def test_short_work_title_requires_its_own_source_and_only_one_repair() -> None:
    from ling.domains.memory.gist_proposal import IncompleteEvidence

    inputs = {"a": "《新叶》这次重录了。", "b": "这首歌的和声已经学会了。"}
    draft = _event("终于能跟着唱和声。")
    item = draft["events"][0]
    item["title"] = {"text": "新叶的练习", "refs": ["b"]}
    item["gist"][0]["refs"] = ["b"]
    with pytest.raises(IncompleteEvidence) as gap:
        validate_proposal(draft, inputs, set(), before_compaction=True)
    assert [p.text for p in gap.value.parts] == ["新叶的练习"]
    with pytest.raises(IncompleteEvidence):
        gap.value.corrected({"parts": [item["title"]]}, inputs, set())
    fixed = gap.value.corrected({"parts": [{"text": "学唱新叶", "refs": ["a"]}]}, inputs, set())
    assert set(fixed.events[0].title.refs) == {"a", "b"}
    assert fixed.events[0].gist[0].refs == ["b"]

    # The title may be repeated in unmarked form. One cited occurrence is enough.
    inputs["b"] = "新叶重录那首，听懂和声了。"
    assert validate_proposal(draft, inputs, set()).events[0].title.refs == ["b"]
