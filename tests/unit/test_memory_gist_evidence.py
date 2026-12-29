"""A short-term cue is not a receipt. A memory with a cut-off exception is unsafe."""

from __future__ import annotations

import pytest

from ling.contracts.v1 import Origin, Visibility
from ling.domains.memory.evidence import render_evidence
from ling.domains.memory.recall import MemoryHit
from ling.kernel.context import _memory_evidence, estimate_tokens


def hit(kind: str, text: str) -> MemoryHit:
    return MemoryHit(
        memory_id="entry", kind=kind, text=text, origin=Origin.model_inference,
        visibility=Visibility.subject_private, confidence=0.8,
        source_event_ids=["message:old"], score=1.0, valid_until=None,
    )


def test_pending_request_has_no_authority_to_assert_completion() -> None:
    recent = hit("recent", "试着申请了退款，正在等下一步。")
    prompt = render_evidence([recent])
    assert recent.text in prompt and "受理" in prompt and "完成" in prompt
    assert "受理" not in render_evidence([hit("gist", "提过退款的事。")])
    assert "受理" not in render_evidence([hit("recent", "刚刚去门口拍了照片。")])


@pytest.mark.parametrize("kind", ["recent", "gist"])
@pytest.mark.parametrize("lane", ["ordinary", "tentative", "tone"])
def test_never_split_a_final_condition_to_fit_the_evidence_lane(kind: str, lane: str) -> None:
    parts = ("一起想过给短片配什么声音。", "还要听听人声和鸟鸣各自的效果。")
    text = "".join(parts * 10) + "只在对方点头后才可以公开。"
    record = hit(kind, text)

    def compile_with_budget(budget: int):
        return _memory_evidence(
            [record], window_id="one", budget=budget, max_items=1, history_roles={},
            evidence_notes={"entry": "记录于31天前"} if lane == "tentative" else {},
            tone_only_ids={"entry"} if lane == "tone" else set(),
        )

    selected, prompt, _ = compile_with_budget(2048)
    assert selected == [record] and text in prompt and "…" not in prompt
    if lane == "tentative":
        assert "记录于31天前" in prompt and "试探口吻" not in prompt
    if lane == "tone":
        assert "不要直接提及" in prompt
    short, rendered, _ = compile_with_budget(estimate_tokens(prompt) - 1)
    assert short == [] and rendered == ""


def test_general_record_excerpt_stays_bounded() -> None:
    long = hit("episode", "这是一条很长的历史材料。" * 40)
    excerpt = render_evidence([long])
    assert long.text not in excerpt and long.text[:239] + "…" in excerpt
