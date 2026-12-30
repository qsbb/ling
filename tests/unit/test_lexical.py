"""Runtime-independent checks for lexical ranking and recall eligibility."""

import math
import random

import pytest

from ling.domains import lexical


def test_postings_keep_document_order_distinct_words_and_all_lengths():
    terms = ["sea_2", "蓝鲸", "猫", "x", "无关"]
    texts = ["蓝 SEA_2 🐋 鲸 sea_2", "", "猫 x", "蓝鲸蓝鲸", "other"]
    expected = ([2, 0, 1, 2, 1], [[0], [0, 3], [2], [], []])
    assert lexical._postings(terms, texts) == expected
    assert lexical._python_postings(terms, texts) == expected


def test_postings_agree_on_mixed_scripts_and_word_boundaries():
    rng = random.Random(42)
    pieces = ["\u4dff", "一", "\u9fff", "\ua000", "㐀", "🐋", "。", "a", "_",
              "Ox", "3", "K", "İ", "\x00", "蓝鲸", "猫", "\n", " "]
    texts = ["".join(rng.choices(pieces, k=rng.randrange(80))) for _ in range(100)]
    terms = sorted(set().union(*(lexical.tokenize(text) for text in texts)))
    assert lexical._postings(terms, texts) == lexical._python_postings(terms, texts)


def test_scores_keep_zeroes_ties_and_document_frequency():
    # Unique term counts [1, 1, 2, 0]. Repetition adds neither length nor weight.
    docs = [("a", "book book"), ("b", "BOOK"), ("c", "book shelf"), ("d", "")]
    scores = lexical.bm25_scores("book", docs)
    idf = math.log(1 + 1.5 / 3.5)
    assert list(scores) == ["a", "b", "c", "d"]
    assert scores["a"] == scores["b"] == pytest.approx(idf)
    assert scores["c"] == pytest.approx(idf * 2.5 / (1 + 1.5 * 1.75))
    assert scores["d"] == 0
    assert lexical.bm25_scores("book", [*docs, ("b", "shelf")])["b"] == 0
    assert lexical.bm25_scores("!", docs) == {}
    assert lexical.bm25_scores("book", []) == {}


def test_lone_surrogate_in_imported_text_remains_a_separator():
    clean = {"a": "海.边", "b": "书店"}
    imported = {"a": "海\ud800边", "b": "书店"}
    assert lexical.score_texts("海边", imported, [{"海边"}]) == lexical.score_texts("海边", clean, [{"海边"}])


@pytest.mark.parametrize("explicit", [True, False])
def test_topic_coverage_is_independent_of_score_and_agrees_with_single_text(explicit):
    texts = {"one": "海边 海边", "two": "海边 书店", "other": "绿茶", "only_score": "红茶"}
    topics = [{"海边", "书店", "散步", "沙滩"}, {"绿茶", "糖", "柠檬"}, set()]
    expected = {"two", "other"} | ({"one"} if explicit else set())
    scores, matched = lexical.score_texts("红茶", texts, topics, explicit=explicit)
    assert matched == expected
    assert matched == {
        key for key, text in texts.items() if lexical.word_match(text, topics, explicit=explicit)
    }
    assert scores["only_score"] > scores["other"] == 0
    assert lexical.score_texts("", texts, topics, explicit=explicit) == ({}, expected)
