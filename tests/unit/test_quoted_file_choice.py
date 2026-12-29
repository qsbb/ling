"""Behavior of the existing structured model choice wire reused for quoted files."""
import json
from types import SimpleNamespace

import pytest

from ling.kernel.voice_quotes import (
    FILE_DECISION_PROMPT,
    QuotedFileCandidate,
    choose_quoted_files,
)
from ling.models.router import StreamOutcome
from ling.ports.model import ModelChunk

A = QuotedFileCandidate(2, "file", "A\x00.txt", 10)
B = QuotedFileCandidate(5, "file", "B.md", None)


@pytest.mark.parametrize(
    ("chunks", "candidates", "implicit", "expected"),
    [
        (['{"action":', '"read"}'], (A,), True, {2}),
        (['{"action":"read"}'], (A,), False, set()),
        (['{"action":"read"}'], (A, B), True, set()),
        (['{"action":"read","items":[5,2]}'], (A, B), False, {2, 5}),
        (['{"action":"read","items":[5]}'], (A, B), False, {5}),
        (['{"action":"read","items":[5,5]}'], (A, B), False, set()),
        (['{"action":"skip","action":"read","items":[5]}'], (A, B), False, set()),
        (['{"action":"read","items":[5,7]}'], (A, B), False, set()),
        (['{"action":"read","items":[5,true]}'], (A, B), False, set()),
        (['{"action":"read","items":[5,2.0]}'], (A, B), False, set()),
        (['{"action":"read","items":["5"]}'], (A, B), False, set()),
        (['{"action":"respond"}'], (A, B), False, set()),
        (['{"action":"read"', "!!!!!"], (A, B), False, set()),
        (['{"action":"read","other":true}'], (A, B), False, set()),
        ([" " * 513, '{"action":"read"}'], (A, B), False, set()),
    ],
)
async def test_choice_reads_only_on_small_explicit_action(chunks, candidates, implicit, expected):
    async def stream(config, *, messages, **kwargs):
        assert messages[0].content == FILE_DECISION_PROMPT
        assert kwargs["profile"] == "life.action" and not kwargs["allow_fallback"]
        user = json.loads(messages[1].content)
        assert user["request"] == "看你有没有空过一眼"
        assert user["quoted_attachment_metadata"][0] == {
            "number": 2, "kind": "file", "name": "A.txt", "size_bytes": 10,
        }
        for delta in chunks:
            yield ModelChunk(delta=delta), StreamOutcome()
        yield ModelChunk(done=True, finish_reason="stop"), StreamOutcome()

    assert await choose_quoted_files(
        SimpleNamespace(stream=stream), object(), "看你有没有空过一眼",
        candidates, allow_implicit=implicit,
    ) == expected


async def test_copying_a_format_example_cannot_pick_a_real_attachment():
    async def stream(config, *, messages, **kwargs):
        instructions = messages[0].content
        copied = '{"action":"respond"}'
        for start, char in enumerate(instructions):
            if char != "{":
                continue
            try:
                example, end = json.JSONDecoder().raw_decode(instructions, start)
            except ValueError:
                continue
            if example.get("action") == "read":
                copied = instructions[start:end]
                break
        yield ModelChunk(delta=copied), StreamOutcome()
        yield ModelChunk(done=True, finish_reason="stop"), StreamOutcome()

    candidates = tuple(QuotedFileCandidate(n, "file", f"note{n}.txt", 10) for n in range(1, 6))
    assert not await choose_quoted_files(SimpleNamespace(stream=stream), object(), "都收到没？", candidates)


async def test_unfinished_choice_is_not_permission_to_open_a_quoted_file():
    async def stream(config, *, messages, **kwargs):
        yield ModelChunk(delta='{"action":"read","items":[2]}'), StreamOutcome()

    assert not await choose_quoted_files(SimpleNamespace(stream=stream), object(), "看看", (A, B))


async def test_failed_choice_never_authorizes_a_download_even_if_it_started_to_say_read():
    async def stream(config, *, messages, **kwargs):
        yield ModelChunk(delta='{"action":"read","items":[2]}'), StreamOutcome()
        raise TimeoutError

    assert not await choose_quoted_files(SimpleNamespace(stream=stream), object(), "可以总结吗", (A,))


async def test_missing_model_or_blank_instruction_does_not_choose():
    async def stream(config, *, messages, **kwargs):
        pytest.fail("empty content is not a choice request")
        yield  # pragma: no cover

    assert not await choose_quoted_files(None, object(), "在吗", (A,))
    assert not await choose_quoted_files(SimpleNamespace(stream=stream), object(), " \t ", (A,))
    assert not await choose_quoted_files(SimpleNamespace(stream=stream), object(), "在吗", ())
