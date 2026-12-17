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


@pytest.mark.parametrize("text", [
    "我最早怎么说路灯倒影的？只要大意。",
    "我上次怎么说路灯倒影的？不要逐字引用。",
    "别管我上次怎么说的，咱们就聊路灯倒影吧。",
    "我当时怎么说路灯倒影的？概括一下就好。",
    "我当时怎么说的？别照抄。",
    "路灯倒影的原话是什么？不用贴出来，讲讲大概就好。",
    "我上次怎么说的？只想知道大概意思。",
    "不要给我看路灯的原话。",
    "她当时是怎么说路灯倒影的？",
])
def test_discussing_wording_without_granting_access(text: str) -> None:
    assert not requests_wording(text)


@pytest.mark.parametrize("text", [
    "我想看路灯倒影的原话，别删字。",
    "我想看路灯倒影那句原话，别加分析。",
    "请逐字引用我说过的路灯倒影那一句。",
    "最早的路灯倒影原话是什么？",
])
def test_verbatim_requests_with_format_constraints(text: str) -> None:
    assert requests_wording(text)


async def test_quote_matches_topic_before_order_and_honors_refusal(logged_in: TestEnv) -> None:
    from tests.integration.test_memory_gists import submit
    from tests.integration.test_memory_policy import _new_session, _publish

    await _publish(logged_in, {"memory": {"gist_mode": "active"}})
    window = await _new_session(logged_in)
    distractor = "今早路灯坏了，晚会暗号是珊瑚贝壳。"
    first = "路灯倒影像只鱼。"
    last = "路灯倒影像一封信。"
    for text in (distractor, first, last):
        await submit(logged_in, window, text)
    async with session_scope() as db:
        await db.execute(update(Message).where(Message.window_id == window).values(
            created_at=Message.created_at - timedelta(days=7),
        ))

    async def render(question: str):
        async with session_scope() as db:
            compiled = await ContextCompiler(db, memory_policy=await published_memory_policy(db)).compile(
                subject_id=logged_in.subject_id, window_id=window, user_text=question,
            )
            prompt = "\n".join(m.content for m in compiled.annotated)
            assert "珊瑚贝壳" not in prompt
            return compiled.experience, prompt

    for question, expected in [
        ("最早的路灯倒影原话是什么？", first),
        ("我上次怎么说路灯倒影的？", last),
        ("请逐字引用我说过的路灯倒影那一句。", last),
    ]:
        result, prompt = await render(question)
        assert result and result.projection and [item["text"] for item in result.items] == [expected]
        assert expected in prompt and (first if expected == last else last) not in prompt

    result, prompt = await render("我最早怎么说路灯倒影的？只要大意。")
    assert result is None and first not in prompt and last not in prompt
    result, prompt = await render("路灯海报的原话是什么？")
    assert result and result.state == "no_match" and first not in prompt and last not in prompt
