"""Behavior of the existing structured model choice wire reused for quoted files."""
from types import SimpleNamespace

import pytest

from ling.kernel.voice_quotes import FILE_DECISION_PROMPT, choose_to_read_file
from ling.models.router import StreamOutcome
from ling.ports.model import ModelChunk


@pytest.mark.parametrize(
    ("chunks", "expected"),
    [
        (['{"action":', '"read"}'], True),
        (['{"action":"respond"}'], False),
        (['{"action":"read"', "!!!!!"], False),
        (['{"action":"read","other":true}'], False),
        ([" " * 513, '{"action":"read"}'], False),
    ],
)
async def test_choice_reads_only_on_small_explicit_action(chunks, expected):
    async def stream(config, *, messages, **kwargs):
        assert messages[0].content == FILE_DECISION_PROMPT
        assert kwargs["profile"] == "dialogue.fast" and not kwargs["allow_fallback"]
        assert messages[1].content == "看你有没有空过一眼"
        for delta in chunks:
            yield ModelChunk(delta=delta), StreamOutcome()

    assert await choose_to_read_file(SimpleNamespace(stream=stream), object(), "看你有没有空过一眼") is expected


async def test_failed_choice_never_authorizes_a_download_even_if_it_started_to_say_read():
    async def stream(config, *, messages, **kwargs):
        yield ModelChunk(delta='{"action":"read"}'), StreamOutcome()
        raise TimeoutError

    assert not await choose_to_read_file(SimpleNamespace(stream=stream), object(), "可以总结吗")


async def test_missing_model_or_blank_instruction_does_not_choose():
    async def stream(config, *, messages, **kwargs):
        pytest.fail("empty content is not a choice request")
        yield  # pragma: no cover

    assert not await choose_to_read_file(None, object(), "在吗")
    assert not await choose_to_read_file(SimpleNamespace(stream=stream), object(), " \t ")
