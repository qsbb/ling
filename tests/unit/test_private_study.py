"""A source can be opened without being cited, but only real passages can be cited."""

from datetime import UTC, datetime, timedelta

import pytest

from ling.domains.private_study import Notebook, passages, ranges, sha256

NOW = datetime(2026, 12, 4, tzinfo=UTC)
END = NOW + timedelta(minutes=30)
TEXTS = {
    "S1": "雨停了。\r\n我收起伞。她没有。",
    "S2": "我收起伞。她却想多听一会儿。雨停了。",
}
OPEN = {"action": "choose", "question": "用谁的视角？", "sources": ["S1", "S2"]}
TRIAL = {
    "action": "trial", "hypothesis": "可以比较不同人物的动作。",
    "work": "我收了伞。她却把伞撑得更高。", "evidence": ["S1.2", "S1.3"],
}
REVIEW = {"action": "test", "work_ref": "W.2", "finding": "动作不同", "method": "用不同人称试写同一动作。"}


def test_evidence_uses_original_character_ranges_including_repeated_phrases_and_line_breaks():
    text = "好。\r\n好。好。\n👋！「嗯？」\nWait... 3.50.\n一行没有标点\n最后一句"
    snippets = passages("P1", text)
    assert list(snippets.values()) == ["好。", "好。", "好。", "👋！", "「嗯？」", "Wait...", " 3.50.", "一行没有标点", "最后一句"]
    assert ranges("P1", text)["P1.3"] == (6, 8)
    for ref, (start, end) in ranges("P1", text).items():
        assert text[start:end] == snippets[ref]


def test_may_cite_two_actual_passages_from_only_one_opened_source():
    book = Notebook(round_limit=1)
    book.advance(OPEN, TEXTS, NOW, END)
    book.advance(TRIAL, TEXTS, NOW, END)
    attempt = book.attempts[0]
    assert attempt.opened == ["S1", "S2"]
    assert attempt.ranges == {"S1.2": (6, 11), "S1.3": (11, 15)}
    assert book.advance({**REVIEW, "action": "finish"}, TEXTS, NOW, END) == "verified"
    assert attempt.work_quote == "她却把伞撑得更高。"


@pytest.mark.parametrize("bad", [["S2.1"], ["S1"], ["S1.02"], ["W.1"], [], [1]])
def test_denies_an_unopened_or_ambiguous_reference_even_if_the_sentence_is_identical(bad):
    book = Notebook(round_limit=1)
    book.advance({**OPEN, "sources": ["S1"]}, TEXTS, NOW, END)
    with pytest.raises(ValueError):
        book.advance({**TRIAL, "evidence": bad}, TEXTS, NOW, END)
    assert not book.attempts


@pytest.mark.parametrize(("expected", "blind", "applied", "checks"), [
    ("A", "A", "B", (True, False)),
    ("A", "B", "A", (False, True)),
    ("A", "B", "B", (False, False)),
    ("A", "A", "A", (True, True)),
    (None, "红色", "蓝色", (None, None)),
])
def test_new_problem_checks_are_independent_of_a_confident_but_unreliable_self_assessment(
    expected, blind, applied, checks,
):
    book = Notebook(round_limit=1, problem="新问题", expected_sha256=sha256(expected) if expected else None)
    for step in (OPEN, TRIAL, REVIEW, {"action": "answer", "text": blind},
                 {"action": "answer", "text": applied}):
        assert book.advance(step, TEXTS, NOW, END) == "scheduled"
    assert book.advance({
        "action": "compare", "blind_ref": "A.1", "applied_ref": "B.1", "finding": "我觉得第二份肯定更好。",
    }, TEXTS, NOW, END) == "verified"
    assert (book.matches(book.blind), book.matches(book.applied)) == checks


def test_can_stop_without_creating_an_artifact_or_keep_a_previous_completed_attempt():
    book = Notebook(round_limit=2)
    book.advance(OPEN, TEXTS, NOW, END)
    assert book.advance({"action": "skip"}, TEXTS, NOW, END) == "skipped"
    other = Notebook(round_limit=2)
    for step in (OPEN, TRIAL, {**REVIEW, "action": "again"}, {
        "action": "choose", "question": "只换视角呢？", "sources": ["S1"],
    }, TRIAL):
        assert other.advance(step, TEXTS, NOW, END) == "scheduled"
    assert other.advance({"action": "skip"}, TEXTS, NOW, END) == "verified"
    assert len(other.attempts) == 1 and other.attempts[0].reviewed_at == NOW


def test_cannot_extend_a_grant_or_borrow_a_question_not_provided():
    book = Notebook(round_limit=1)
    with pytest.raises(ValueError):
        book.advance({**OPEN, "after_minutes": 30}, TEXTS, NOW, END)
    book.advance(OPEN, TEXTS, NOW, END)
    book.advance(TRIAL, TEXTS, NOW, END)
    with pytest.raises(ValueError):
        book.advance(REVIEW, TEXTS, NOW, END)
    with pytest.raises(ValueError):
        book.advance({**REVIEW, "action": "again"}, TEXTS, NOW, END)
    assert book.stage == "review" and not book.attempts[0].reviewed_at
