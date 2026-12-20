"""Synthetic model output replayed through the real index, prompt and withdrawal paths."""

from __future__ import annotations

from contextlib import nullcontext
from datetime import timedelta

import pytest
from sqlalchemy import select, update
from sqlalchemy.ext.asyncio import AsyncSession

from ling import worker
from ling.domains.memory.gist_store import projections_current
from ling.domains.memory.recall import _EPISODE_LIMIT
from ling.infra.db import build_engine, session_scope
from ling.infra.models import MemoryGist, Message, utcnow
from ling.kernel.context import ContextCompiler
from ling.settings.service import published_memory_policy
from tests.integration.conftest import TestEnv
from tests.integration.test_memory_gist_library import BASE
from tests.integration.test_memory_gists import Router, latest, submit
from tests.integration.test_memory_policy import _new_session, _publish

pytestmark = pytest.mark.w0_web
A = "昨晚十点四十七下班，特地绕了二十分钟去旧书店那边。"
B = "旧书店我都没进去。我喜欢的是雨后那条街，水里还有一排路灯。"
STORY = "对方昨晚下班后绕到旧书店那边却没进店，真正喜欢的是雨后那条街和水里的一排路灯。"
QUESTION = "还记得我下班绕路去看的那一排亮光吗？"


async def setup_story(env: TestEnv, monkeypatch):
    window = await _new_session(env)
    for text in (A, B, "谢谢，晚安。"):
        await submit(env, window, text)
    await _publish(env, {"memory": {"gist_mode": "active"}})
    async with session_scope() as db:
        await db.execute(update(Message).where(Message.window_id == window).values(
            created_at=Message.created_at - timedelta(days=7),
        ))
    router = Router()
    router.result = {"recent": None, "events": [{
        "previous": None, "title": {"text": "雨后街灯", "refs": ["b"]},
        "gist": [{"text": STORY, "refs": ["a", "b"]}], "detail": None,
    }]}
    monkeypatch.setattr(worker, "_MEMORY_ROUTER", router)
    queued = await env.client.post(BASE + "/refresh", json={"action": "history"})
    assert queued.json()["queued"] == 3
    await worker.handle_memory_gist(await latest())
    async with session_scope() as db:
        entry = (await db.scalars(select(MemoryGist))).one()
    return window, entry


async def render(env: TestEnv, window: str, q: str, *, session: AsyncSession | None = None):
    async with (nullcontext(session) if session is not None else session_scope()) as db:
        # The real turn releases the parent's connection before starting automatic recall.
        result = await ContextCompiler(
            db, memory_policy=await published_memory_policy(db), before_recall=db.commit,
        ).compile(
            subject_id=env.subject_id, window_id=window, user_text=q,
        )
    assert not result.meta.get("recall_budget_tripped"), result.meta.get("recall_ms")
    assert "recall_error" not in result.meta, result.meta.get("recall_error")
    return result, "\n".join(m.content for m in result.annotated)


async def test_tied_terms_do_not_bury_the_scene(logged_in: TestEnv, monkeypatch: pytest.MonkeyPatch) -> None:
    window, entry = await setup_story(logged_in, monkeypatch)
    result, prompt = await render(logged_in, window, QUESTION)
    assert result.memory_ids == [entry.id] and STORY in prompt
    async with session_scope() as db:
        db.add_all([
            MemoryGist(
                id=f"movie_{n}", batch_id=entry.batch_id, title=f"电影放映场次 {n}",
                gist=f"谈起下班后一起去看电影的经历，场次 {n}。",
                mentioned_at=entry.mentioned_at + timedelta(seconds=n + 1), evidence=entry.evidence,
            ) for n in range(201)
        ])
    result, prompt = await render(logged_in, window, QUESTION)
    assert result.memory_ids == [entry.id] and STORY in prompt
    assert "电影" not in prompt and B not in prompt
    assert result.meta["gist_candidates"] > result.meta["gist_selected"] == 1
    assert result.meta["gist_shortlist"] >= 1
    # Keep one connection for the caller and the independent lookup to share.
    engine = build_engine(logged_in.settings, pool_size=1, max_overflow=0)
    try:
        async with AsyncSession(engine, expire_on_commit=False) as db:
            movie, prompt = await render(logged_in, window, "你还记得一起去看电影的事吗？", session=db)
            await db.commit()
    finally:
        await engine.dispose()
    assert movie.meta["gist_candidates"] == _EPISODE_LIMIT
    assert movie.memory_ids and movie.memory_ids[0].startswith("movie_") and "电影的经历" in prompt
    assert STORY not in prompt

    # The shared batch still depends on inputs that none of the films cited.
    refs = {ref for ref in movie.context_sources if ref.startswith("gist:")}
    assert refs
    async with session_scope() as db:
        assert await projections_current(db, sources=refs, subject_id=logged_in.subject_id, window_id=window)
        source = (await db.scalars(select(Message).where(
            Message.window_id == window, Message.text == "谢谢，晚安。",
        ))).one()
        source.memory_hidden_at = utcnow()
    async with session_scope() as db:
        assert not await projections_current(db, sources=refs, subject_id=logged_in.subject_id, window_id=window)
    blocked, prompt = await render(logged_in, window, "你还记得一起去看电影的事吗？")
    assert blocked.meta["gist_candidates"] == 0 and not blocked.memory_ids and "电影的经历" not in prompt


async def test_citations_stay_with_their_own_summary(logged_in: TestEnv, monkeypatch: pytest.MonkeyPatch) -> None:
    window, entry = await setup_story(logged_in, monkeypatch)
    # The question has no direct match in this summary. Only A and B together
    # supply the two cues. Newer siblings cite B alone, even though they use
    # identical wording and their batch also contains A.
    summary = "对方绕到旧书店附近却没进店，更在意雨后街面和水里的路灯。"
    async with session_scope() as db:
        saved = await db.get_one(MemoryGist, entry.id)
        saved.gist = summary
        second = (await db.scalars(select(Message.id).where(
            Message.window_id == window, Message.text == B,
        ))).one()
        db.add_all(MemoryGist(
            id=f"sibling_{n}", batch_id=entry.batch_id, title=entry.title, gist=summary,
            mentioned_at=entry.mentioned_at + timedelta(seconds=n + 1),
            evidence={**entry.evidence, "gist": [[second]]},
        ) for n in range(_EPISODE_LIMIT + 1))
    result, prompt = await render(logged_in, window, QUESTION)
    assert result.meta["gist_candidates"] == 1 and result.memory_ids == [entry.id]
    assert summary in prompt and A not in prompt and B not in prompt
    async with session_scope() as db:
        (await db.get_one(MemoryGist, entry.id)).muted = True
    blocked, prompt = await render(logged_in, window, QUESTION)
    assert blocked.meta["gist_candidates"] == 0 and summary not in prompt


async def test_quoted_action_survives_independent_withdrawal(logged_in: TestEnv, monkeypatch: pytest.MonkeyPatch) -> None:
    window, entry = await setup_story(logged_in, monkeypatch)
    path = f"{BASE}/{entry.id}"
    revision = (await logged_in.client.get(BASE)).json()["items"][0]["revision"]
    response = await logged_in.client.get(f"{path}/source/1", params={"revision": revision})
    assert response.json()["text"] == B
    plan = {"action": "forget", "position": 1, "revision": revision}
    ticket = (await logged_in.client.post(path + "/impact", json=plan)).json()["ticket"]
    assert (await logged_in.client.post(path, json={**plan, "ticket": ticket})).status_code == 200
    result, prompt = await render(logged_in, window, "我下班绕路的原话是什么？")
    assert A in prompt and result.experience and result.experience.projection
    assert STORY not in prompt and B not in prompt
    denied, prompt = await render(logged_in, window, "我形容路灯的原话是什么？")
    assert denied.experience and not denied.experience.items and B not in prompt and A not in prompt


async def test_unrelated_or_ambiguous_cue_does_not_reveal_old_quotes(logged_in: TestEnv) -> None:
    window = await _new_session(logged_in)
    await _publish(logged_in, {"memory": {"gist_mode": "active"}})
    for text in ("下班，偶尔绕到车站买点水果。", "下班，特地绕到花市买过花。"):
        await submit(logged_in, window, text)
    async with session_scope() as db:
        await db.execute(update(Message).where(Message.window_id == window).values(
            created_at=Message.created_at - timedelta(days=7),
        ))
    for query in ("我下班绕路的原话是什么？", "我下班聚餐的原话是什么？"):
        result, prompt = await render(logged_in, window, query)
        assert result.experience and not result.experience.items
        assert "水果" not in prompt and "花市" not in prompt
    result, prompt = await render(logged_in, window, "下班去花市买过花的原话是什么？")
    assert result.experience and "花市" in prompt and "水果" not in prompt


async def test_counts_distinguish_skipped_duplicate_and_selected(logged_in: TestEnv, monkeypatch: pytest.MonkeyPatch) -> None:
    from ling.ports.config import MemoryPolicy
    from tests.integration.test_memory_gists import start

    window = await start(logged_in)
    await submit(logged_in, window, "我还在想那天回家的事。")
    router = Router()
    router.result = {"recent": {"topic": {"text": "聊到绕路那天", "refs": ["a"]}, "open_questions": []}, "events": []}
    monkeypatch.setattr(worker, "_MEMORY_ROUTER", router)
    await worker.handle_memory_gist(await latest())
    question = "后来呢"
    duplicate, text = await render(logged_in, window, question)
    assert duplicate.meta["recent_candidates"] == duplicate.meta["recent_shortlist"] == 1
    assert duplicate.meta["recent_selected"] == 0 and "聊到绕路那天" not in text
    async with session_scope() as db:
        await db.execute(update(Message).where(Message.window_id == window).values(
            created_at=Message.created_at - timedelta(days=7),
        ))
    selected, text = await render(logged_in, window, question)
    assert selected.meta["recent_selected"] == 1 and "聊到绕路那天" in text
    assert selected.meta["gist_candidates"] == selected.meta["gist_selected"] == 0
    async with session_scope() as db:
        skipped = await ContextCompiler(db, memory_policy=MemoryPolicy(
            gist_mode="active", max_injected_memories=0,
        )).compile(subject_id=logged_in.subject_id, window_id=window, user_text=question)
    assert skipped.meta["memory_recall_skipped"] == "disabled_by_policy"
    assert "recent_candidates" not in skipped.meta and "gist_selected" not in skipped.meta


async def test_one_weak_candidate_cannot_reveal_an_unrelated_quote(logged_in: TestEnv) -> None:
    window = await _new_session(logged_in)
    await _publish(logged_in, {"memory": {"gist_mode": "active"}})
    question = "我最早提过河岸晨读的原话是什么？"
    for text in ("河岸有晨雾。联络簿封面用海棠红。", "河岸晨雾散了。"):
        await submit(logged_in, window, text)
        async with session_scope() as db:
            await db.execute(update(Message).where(Message.window_id == window).values(
                created_at=Message.created_at - timedelta(days=7),
            ))
        blocked, prompt = await render(logged_in, window, question)
        assert blocked.experience and not blocked.experience.items
        assert "海棠红" not in prompt and "晨雾" not in prompt
    await submit(logged_in, window, "河岸，今天晨读记得戴帽。")
    async with session_scope() as db:
        await db.execute(update(Message).where(Message.window_id == window).values(
            created_at=Message.created_at - timedelta(days=7),
        ))
    positive, prompt = await render(logged_in, window, question)
    assert positive.experience and positive.experience.projection and "记得戴帽" in prompt
    assert "海棠红" not in prompt and "晨雾" not in prompt
