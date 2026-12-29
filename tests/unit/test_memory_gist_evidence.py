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


def test_general_record_excerpt_stays_bounded_and_marks_omitted_context() -> None:
    long = hit("episode", "之前约在周六。" + "这是一条很长的历史材料。" * 40 + "后来改到周日。")
    excerpt = render_evidence([long])
    assert long.text not in excerpt and "中间省略" in excerpt
    assert "之前约在周六" in excerpt and "后来改到周日" in excerpt


def test_use_spare_evidence_budget_without_losing_other_records() -> None:
    from dataclasses import replace

    long = hit("episode", "先前约在周六。" + "几句闲话。" * 90 + "后来改到周日。")
    short = replace(hit("assertion", "我喜欢冬天喝热茶。"), memory_id="tea")

    def compile_with_budget(budget):
        return _memory_evidence(
            [long, short], window_id="one", budget=budget, max_items=2, history_roles={},
            evidence_notes={}, tone_only_ids=set(),
        )

    selected, full, _ = compile_with_budget(1024)
    assert selected == [long, short] and long.text in full and short.text in full
    selected, limited, _ = compile_with_budget(420)
    assert selected == [long, short] and "中间省略" in limited
    assert "后来改到周日" in limited and short.text in limited and estimate_tokens(limited) <= 420
