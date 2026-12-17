"""Count text from the compiled message lanes without logging any of it."""

from __future__ import annotations

from datetime import timedelta

import pytest
from sqlalchemy import update

from ling.infra.db import session_scope
from ling.infra.models import Message
from tests.integration.conftest import TestEnv
from tests.integration.test_memory_gist_retrieval import render
from tests.integration.test_memory_gists import GIST, RAW, consolidate

pytestmark = pytest.mark.w0_web


async def test_live_history_and_explicit_record_lengths_stay_separate(
    logged_in: TestEnv, monkeypatch: pytest.MonkeyPatch,
) -> None:
    window = await consolidate(logged_in, monkeypatch)

    async def exposure(query: str):
        out, text = await render(logged_in, window, query)
        counts = out.meta
        assert counts["context_chars"] == sum(len(m.content) for m in out.annotated)
        assert counts["history_chars"] == sum(len(m.content) for m in out.annotated if m.key == "history")
        return text, counts["history_chars"], counts["record_chars"]

    question = "还记得旧书店外的路灯吗？"
    text, history, records = await exposure(question)
    assert RAW in text and history >= len(RAW) and records == 0
    async with session_scope() as db:
        await db.execute(update(Message).where(Message.window_id == window).values(
            created_at=Message.created_at - timedelta(days=7),
        ))
    text, history, records = await exposure(question)
    assert GIST in text and RAW not in text and history == records == 0
    text, history, records = await exposure("我形容路灯的原话是什么？")
    assert RAW in text and history == 0 and records == len(RAW)
    text, history, records = await exposure("我说带伞的原话是什么？")
    assert RAW not in text and history == records == 0
