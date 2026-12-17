"""The conversation needs the subject of an impression and its speaker, even after an idle gap."""

from __future__ import annotations

from datetime import timedelta

import pytest
from sqlalchemy import select, update

from ling import worker
from ling.infra.db import session_scope
from ling.infra.models import MemoryGist, MemoryGistBatch, Message
from tests.integration.conftest import TestEnv
from tests.integration.test_memory_gist_retrieval import A, B, render
from tests.integration.test_memory_gists import Router, latest, submit
from tests.integration.test_memory_policy import _new_session, _publish

pytestmark = pytest.mark.w0_web
REQUEST = "面试结果出来我自己说，这几天先别追着问。"
TOPIC = "先不问面试结果"
BOUNDARY = "对方打算等结果出来后主动说，这几天不要追问。"


async def event(
    env: TestEnv, monkeypatch: pytest.MonkeyPatch, messages: list[str], title: str, gist: str,
) -> tuple[str, str]:
    await _publish(env, {"memory": {"gist_mode": "active"}})
    window = await _new_session(env)
    for text in messages:
        await submit(env, window, text)
    router = Router()
    monkeypatch.setattr(worker, "_MEMORY_ROUTER", router)

    async def propose(config, *, profile, messages, **kwargs):
        import json

        refs = [item["id"] for item in json.loads(messages[1].content)["messages"] if item["role"] == "user"]
        router.result = {"recent": None, "events": [{
            "previous": None, "title": {"text": title, "refs": refs},
            "gist": [{"text": gist, "refs": refs}], "detail": None,
        }]}
        async for chunk in Router.stream(router, config, profile=profile, messages=messages, **kwargs):
            yield chunk

    monkeypatch.setattr(router, "stream", propose)
    await worker.handle_memory_gist(await latest())
    async with session_scope() as db:
        row = (await db.scalars(select(MemoryGist))).one()
        assert row.title == title and row.gist == gist
        return window, row.id


async def move_back(hours: int) -> None:
    async with session_scope() as db:
        delta = timedelta(hours=hours)
        await db.execute(update(Message).values(created_at=Message.created_at - delta))
        await db.execute(update(MemoryGistBatch).values(last_at=MemoryGistBatch.last_at - delta))
        await db.execute(update(MemoryGist).values(mentioned_at=MemoryGist.mentioned_at - delta))


async def test_specific_topic_only_in_title_stays_with_the_gist(
    logged_in: TestEnv, monkeypatch: pytest.MonkeyPatch,
) -> None:
    window, ident = await event(logged_in, monkeypatch, [REQUEST], TOPIC, BOUNDARY)
    _, prompt = await render(logged_in, window, "还是没消息。")
    assert REQUEST in prompt and BOUNDARY not in prompt
    await move_back(4)
    resumed, prompt = await render(logged_in, window, "面试结果仍然没出来。")
    assert ident in resumed.memory_ids and BOUNDARY in prompt
    assert TOPIC in prompt and REQUEST not in prompt
    _, unrelated = await render(logged_in, window, "晚上吃点什么好？")
    assert TOPIC not in unrelated and BOUNDARY not in unrelated and REQUEST not in unrelated


async def test_waiting_for_news_only_resumes_a_current_local_topic(
    logged_in: TestEnv, monkeypatch: pytest.MonkeyPatch,
) -> None:
    window, ident = await event(logged_in, monkeypatch, [REQUEST], TOPIC, BOUNDARY)
    await move_back(4)
    question = "还是没消息。"
    resumed, prompt = await render(logged_in, window, question)
    assert ident in resumed.memory_ids and TOPIC in prompt and BOUNDARY in prompt and REQUEST not in prompt
    for where, text in ((await _new_session(logged_in), question), (window, "快递还是没消息。")):
        other, prompt = await render(logged_in, where, text)
        assert ident not in other.memory_ids and TOPIC not in prompt and BOUNDARY not in prompt
    async with session_scope() as db:
        active = await db.get_one(MemoryGist, ident)
        active.muted = True
    muted, prompt = await render(logged_in, window, question)
    assert ident not in muted.memory_ids and BOUNDARY not in prompt
    async with session_scope() as db:
        active = await db.get_one(MemoryGist, ident)
        active.muted = False
        db.add(MemoryGist(
            id="other_update", batch_id=active.batch_id, evidence=active.evidence, mentioned_at=active.mentioned_at,
            title="约稿的进展", gist="还在等对方的答复。",
        ))
    ambiguous, prompt = await render(logged_in, window, question)
    assert not ambiguous.memory_ids and "约稿" not in prompt and BOUNDARY not in prompt
    async with session_scope() as db:
        await db.delete(await db.get_one(MemoryGist, "other_update"))
    await move_back(12)
    expired, prompt = await render(logged_in, window, question)
    assert ident not in expired.memory_ids and TOPIC not in prompt and BOUNDARY not in prompt
    named, prompt = await render(logged_in, window, "你还记得我的面试吗？")
    assert ident in named.memory_ids and TOPIC in prompt and BOUNDARY in prompt


async def test_third_party_preference_is_a_report_not_their_own_confirmation(
    logged_in: TestEnv, monkeypatch: pytest.MonkeyPatch,
) -> None:
    correction = "喜欢那家店的是我朋友小松，我喜欢的还是雨后的那条街。"
    title = "雨后街景偏好"
    story = "对方喜欢雨后街面映着路灯，旧书店是小松喜欢的，不是对方。"
    window, ident = await event(logged_in, monkeypatch, [A, B, correction], title, story)
    await move_back(48)
    remembered, prompt = await render(logged_in, window, "谁喜欢那家旧书店？")
    assert remembered.memory_ids == [ident] and story in prompt and title not in prompt
    assert "转述" in prompt and "本人确认" in prompt
    assert all(raw not in prompt for raw in (A, B, correction))


@pytest.mark.parametrize(("raw", "story", "expected"), [
    ("老师答应出了通知就联系我，蓝染课的名单还没发。", "对方还在等蓝染课的录取通知。", True),
    ("老师今天打了电话告诉我录上了，我的蓝染课报到也办完啦。", "对方已收到蓝染课录取通知，手续也办妥了。", False),
    ("蓝染课和雕刻课会分开寄消息，两边都没等到。", "对方在等蓝染课和雕刻课各自的录取通知。", False),
    ("本来在等蓝染课回音，今天说我可以去了！", "蓝染课等了好久的通知终于来了。", False),
])
async def test_unnamed_update_needs_one_unfinished_subject(
    logged_in: TestEnv, monkeypatch: pytest.MonkeyPatch, raw: str, story: str, expected: bool,
) -> None:
    window, ident = await event(logged_in, monkeypatch, [raw], "蓝染课的报名", story)
    await move_back(4)
    named, explicit = await render(logged_in, window, "记得蓝染课的报名吗？")
    assert ident in named.memory_ids and story in explicit and raw not in explicit
    implicit, text = await render(logged_in, window, "还是没消息。")
    assert (ident in implicit.memory_ids) is expected and (story in text) is expected
    assert raw not in text


@pytest.mark.parametrize(("topic", "open_topic"), [
    ("还在等搬家的答复。", True),
    ("报名结果还没出来。", True),
    ("试镜的消息尚未收到。", True),
    ("想等比赛结果出来再跟我讲。", True),
    ("准备问报名结果。", False),
    ("在等比赛结果，也在等面试回复。", False),
    ("对方不打算再等试镜通知。", False),
    ("要等录取通知，但申请已经撤回。", False),
    ("昨晚收到了报名结果。", False),
    ("还在等不同学校各自的回复。", False),
])
def test_ambiguous_or_finished_progress_in_recent_topics(topic: str, open_topic: bool) -> None:
    from ling.domains.memory.recall_query import has_progress_topic

    assert has_progress_topic(topic) is open_topic
