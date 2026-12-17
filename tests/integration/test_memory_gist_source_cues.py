"""Cited words can locate a summary without becoming part of it."""

from __future__ import annotations

from datetime import timedelta

import pytest
from sqlalchemy import select, update

from ling.infra.db import session_scope
from ling.infra.models import MemoryGist, Message, utcnow
from tests.integration.conftest import TestEnv
from tests.integration.test_memory_gist_retrieval import QUESTION, A, B, render, setup_story
from tests.integration.test_memory_policy import _new_session

pytestmark = pytest.mark.w0_web
COARSE = "对方绕到旧书店附近却没进店，更在意雨后街面和水里的路灯。"


async def short_story(env: TestEnv, monkeypatch: pytest.MonkeyPatch) -> tuple[str, MemoryGist]:
    window, entry = await setup_story(env, monkeypatch)
    async with session_scope() as db:
        saved = await db.get_one(MemoryGist, entry.id)
        saved.title = "旧书店旁的雨后街灯"
        saved.gist = COARSE
    return window, saved


async def test_cue_not_in_summary_survives_candidate_limit(logged_in: TestEnv, monkeypatch: pytest.MonkeyPatch) -> None:
    window, entry = await short_story(logged_in, monkeypatch)
    async with session_scope() as db:
        # Even records referring to the very same conversation should not all
        # inherit every cue in it. Only the first one is about the street.
        db.add_all(MemoryGist(
            id=f"film_{n}", batch_id=entry.batch_id, title=f"电影放映场次 {n}",
            gist="谈起下班后一起去看电影的经历。", evidence=entry.evidence,
            mentioned_at=entry.mentioned_at + timedelta(seconds=n + 1),
        ) for n in range(201))
    found, text = await render(logged_in, window, QUESTION)
    assert found.memory_ids == [entry.id] and COARSE in text
    assert not any(raw in text for raw in [A, B, "十点四十七", "电影放映", "一起去看电影"])
    assert found.meta["gist_candidates"] > found.meta["gist_selected"] == 1
    movie, text = await render(logged_in, window, "还记得一起看电影的事吗？")
    assert movie.memory_ids and movie.memory_ids[0].startswith("film_")
    assert "看电影的经历" in text and COARSE not in text


async def test_only_current_window_message_citations_can_match(logged_in: TestEnv, monkeypatch: pytest.MonkeyPatch) -> None:
    window, entry = await short_story(logged_in, monkeypatch)
    found, text = await render(logged_in, window, QUESTION)
    assert found.memory_ids == [entry.id] and COARSE in text and A not in text and B not in text
    for query in ["还记得我下班去聚餐的事吗？", "还记得我说谢谢晚安的时候吗？", "下班和一排"]:
        other, text = await render(logged_in, window, query)
        assert not other.memory_ids and COARSE not in text
    other, text = await render(logged_in, await _new_session(logged_in), QUESTION)
    assert not other.memory_ids and COARSE not in text
    async with session_scope() as db:
        # A title reference or an unrelated source from the same batch is not a gist citation.
        saved = await db.get_one(MemoryGist, entry.id)
        saved.evidence = {**saved.evidence, "gist": [saved.evidence["title"]]}
    no_match, text = await render(logged_in, window, QUESTION)
    assert not no_match.memory_ids and COARSE not in text
    yes, text = await render(logged_in, window, "还记得旧书店旁的雨后街灯吗？")
    assert entry.id in yes.memory_ids and COARSE in text and yes.meta["gist_selected"] == 1
    assert A not in text and B not in text


async def test_no_matching_hidden_or_revised_inputs(logged_in: TestEnv, monkeypatch: pytest.MonkeyPatch) -> None:
    window, entry = await short_story(logged_in, monkeypatch)
    for flag in ("edited", "muted"):
        async with session_scope() as db:
            await db.execute(update(MemoryGist).where(MemoryGist.id == entry.id).values({flag: True}))
        blocked, text = await render(logged_in, window, QUESTION)
        assert not blocked.memory_ids and COARSE not in text
        async with session_scope() as db:
            await db.execute(update(MemoryGist).where(MemoryGist.id == entry.id).values({flag: False}))
        allowed, text = await render(logged_in, window, QUESTION)
        assert allowed.memory_ids == [entry.id] and COARSE in text
    async with session_scope() as db:
        unrelated = (await db.scalars(select(Message).where(Message.text == "谢谢，晚安。"))).one()
        unrelated.memory_hidden_at = utcnow()
    withdrawn, text = await render(logged_in, window, QUESTION)
    assert not withdrawn.memory_ids and COARSE not in text and not withdrawn.meta["gist_candidates"]
