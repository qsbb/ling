"""Lexical scoring over one caller-authorized batch, without database or model access."""

from __future__ import annotations

import math
import re
from collections import Counter
from collections.abc import Sequence
from itertools import chain

_K1 = 1.5
_B = 0.75


def tokenize(text: str) -> set[str]:
    """Distinct ASCII words and Han bigrams, joining Han across separators."""
    lowered = text.lower()
    tokens = set(re.findall(r"[a-z0-9_]{2,}", lowered))
    han = re.sub(r"[^\u4e00-\u9fff]", "", lowered)
    tokens.update(han[i : i + 2] for i in range(len(han) - 1))
    if len(han) == 1:
        tokens.add(han)
    return tokens


def _python_postings(terms: list[str], documents: list[str]) -> tuple[list[int], list[list[int]]]:
    lengths = []
    postings: dict[str, list[int]] = {term: [] for term in terms}
    for position, document in enumerate(documents):
        words = tokenize(document)
        lengths.append(len(words))
        for term in words.intersection(postings.keys()):
            postings[term].append(position)
    return lengths, list(postings.values())


try:
    from ling_native import term_postings as _postings
except ModuleNotFoundError as exc:
    if exc.name != "ling_native":
        raise
    _postings = _python_postings


def _matches(count: int, size: int, explicit: bool) -> bool:
    return count > 0 and (explicit or count * 3 >= size)


def word_match(text: str, topics: list[set[str]], *, explicit: bool) -> bool:
    words = tokenize(text)
    return any(_matches(len(topic & words), len(topic), explicit) for topic in topics)


def score_texts(
    query: str, texts: dict[str, str], topics: Sequence[set[str]] = (), *, explicit: bool = False,
) -> tuple[dict[str, float], set[str]]:
    """Use the same term postings for BM25 and topic coverage. Keep IDs in the caller."""
    query_terms = tokenize(query)
    if not texts or not (query_terms or any(topics)):
        return {}, set()
    terms = list(dict.fromkeys(chain(query_terms, *topics)))
    documents = list(texts.values())
    try:
        lengths, positions = _postings(terms, documents)
    except UnicodeEncodeError:
        # JSON can carry lone surrogates. Python treats them as separators, Rust str cannot.
        lengths, positions = _python_postings(terms, documents)
    postings = dict(zip(terms, positions, strict=True))
    ids = list(texts)
    matches: set[str] = set()
    for topic in topics:
        counts = Counter(i for term in topic for i in postings[term])
        matches.update(ids[i] for i, n in counts.items() if _matches(n, len(topic), explicit))

    if not query_terms:
        return {}, matches
    # The tokenizer deduplicates terms, so each matching document has frequency one.
    # Accumulate in the original query order to preserve ties in downstream ranking.
    total = len(ids)
    average = max(1e-9, sum(lengths) / total)
    scores = [0.0] * total
    for term in query_terms:
        hits = postings[term]
        if not hits:
            continue
        df = len(hits)
        idf = math.log(1 + (total - df + 0.5) / (df + 0.5))
        for i in hits:
            denom = 1 + _K1 * (1 - _B + _B * lengths[i] / average)
            scores[i] += idf * (_K1 + 1) / denom
    return dict(zip(ids, scores, strict=True)), matches


def bm25_scores(query: str, docs: list[tuple[str, str]]) -> dict[str, float]:
    scores, _ = score_texts(query, dict(docs))
    return scores
