"""A loose conversational cue may find an experience. Only a quote request opens a record."""

from __future__ import annotations

from datetime import timedelta

import pytest
from sqlalchemy import select, update

from ling.domains.memory.experience import requests_wording
from ling.infra.db import session_scope
from ling.infra.models import MemoryGist, Message
from ling.kernel.context import ContextCompiler
from ling.settings.service import published_memory_policy
from tests.integration.conftest import TestEnv
from tests.integration.test_memory_gists import GIST, RAW, consolidate

pytestmark = pytest.mark.w0_web


async def test_old_scene_and_selective_wording(logged_in: TestEnv, monkeypatch: pytest.MonkeyPatch) -> None:
    window = await consolidate(logged_in, monkeypatch)
    async with session_scope() as db:
        await db.execute(update(Message).where(Message.window_id == window).values(
            created_at=Message.created_at - timedelta(days=7),
        ))
        source = (await db.scalars(select(MemoryGist))).one()
        # More distractors than the old 200-row cap, on the same authorized source.
        # This fixture measures competition between events, not source partitioning.
        db.add_all([
            MemoryGist(
                id=f"gist_extra_{n}", batch_id=source.batch_id,
                title=f"电影放映场次 {n}", gist="谈起下班后一起去看电影的经历。",
                mentioned_at=source.mentioned_at + timedelta(seconds=n + 1),
                evidence=source.evidence,
            )
            for n in range(201)
        ])

    async def render(q: str):
        async with session_scope() as db:
            compiled = await ContextCompiler(db, memory_policy=await published_memory_policy(db)).compile(
                subject_id=logged_in.subject_id, window_id=window, user_text=q,
            )
            return "\n".join(m.content for m in compiled.annotated), compiled

    for q in ("又下雨了，旧书店那边的路灯应该亮了吧。", "路灯又亮了。"):
        text, ctx = await render(q)
        assert GIST in text and RAW not in text and ctx.memory_ids == [source.id]
        assert ctx.experience is None
    for q in ("今天泡了杯热茶，坐一会儿。", "等下要去买书包，顺路买灯泡。"):
        text, ctx = await render(q)
        assert not ctx.memory_ids and GIST not in text and RAW not in text
    for q in ("我不想看路灯那句的原话。", "路灯那次不要查原文，记得大意就好。", "能看看你当时的原话吗？"):
        text, ctx = await render(q)
        assert RAW not in text and ctx.experience is None
    text, ctx = await render("那回我说绕了多久去旧书店？想看看我当时的原话。")
    assert RAW in text and GIST not in text and ctx.experience and len(ctx.experience.items) == 1
    assert not ctx.memory_ids
    assert f"message:{ctx.experience.items[0]['message_id']}" in ctx.context_sources


def test_explicit_wording_is_separate_from_discussing_a_quote() -> None:
    assert requests_wording("我想看看我那时的原话。")
    assert requests_wording("请给我看一下上次谈收音机的原文")
    assert requests_wording("当时我怎么说的？")
    for text in (
        "我看到过原话。", "原文很长，咱们接着说。", "后来怎么样了？", "想知道结果，不用复述原话。",
        "别翻出我那句原话了", "我没说要查原文", "不用回忆了，我只想知道大意，原话不用看。",
        "你当时的原话是什么？",
    ):
        assert not requests_wording(text), text
