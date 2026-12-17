"""The emergency read fallback must not silently restore transcript recall."""

from __future__ import annotations

from datetime import timedelta

import pytest
from sqlalchemy import func, select, update

from ling import worker
from ling.domains.memory.gist_store import TOPIC
from ling.infra.db import session_scope
from ling.infra.models import ConfigRevision, MemoryGist, Message, OutboxEvent
from ling.kernel.context import ContextCompiler
from ling.settings.service import published_memory_policy
from tests.integration.conftest import TestEnv
from tests.integration.test_memory_gists import (
    GIST,
    RAW,
    Router,
    consolidate,
    latest,
    start,
    submit,
)
from tests.integration.test_memory_policy import _new_session, _publish

pytestmark = pytest.mark.w0_web


async def _prompt(env: TestEnv, window: str, text: str = "还记得旧书店外的路灯吗？") -> str:
    async with session_scope() as db:
        compiled = await ContextCompiler(db, memory_policy=await published_memory_policy(db)).compile(
            subject_id=env.subject_id, window_id=window, user_text=text,
        )
        return "\n".join(m.content for m in compiled.annotated)


async def test_conjunction_inside_a_place_name_does_not_split_the_cue(logged_in: TestEnv) -> None:
    await _publish(logged_in, {"memory": {"gist_mode": "records"}})
    window = await _new_session(logged_in)
    source = "我在颐和园碰到了老朋友，约好明天去和平广场。"
    await submit(logged_in, window, source)
    async with session_scope() as db:
        await db.execute(update(Message).where(Message.window_id == window).values(
            created_at=Message.created_at - timedelta(days=7),
        ))
    for query in ("和平广场的原话是什么？", "我说过颐和园的原话是什么？", "上次提到和平广场和颐和园的原话是什么？"):
        assert source in await _prompt(logged_in, window, query)
    assert source not in await _prompt(logged_in, window, "上次提到和平广场和双塔的原话是什么？")


async def test_paired_original_cues_require_one_visible_message(logged_in: TestEnv) -> None:
    await _publish(logged_in, {"memory": {"gist_mode": "records"}})
    window = await _new_session(logged_in)
    both = "天文馆旁那棵大树下，有人遗落了一把红伞。"
    first = "后来聊到天文馆和门票，开放日是周日。"
    second = "红伞放在玄关的柜子里。"
    separate = "我们去了天文馆。另一件事，红伞在家。"
    other = "天文馆那边有人带了一把红伞，伞柄上有小熊。"
    excluded = (first, second, other, separate)
    for text in (both, first, second, separate):
        await submit(logged_in, window, text)
    await submit(logged_in, await _new_session(logged_in), other)
    async with session_scope() as db:
        await db.execute(update(Message).values(created_at=Message.created_at - timedelta(days=7)))
    questions = (
        "上次聊到天文馆和红伞的原话是什么？",
        "上次聊到天文馆和红伞的那句原话是什么？",
        "上次提到红伞和天文馆的原话是什么？",
        "上次聊到天文馆 和 红伞的原话是什么？",
    )
    for question in questions:
        answer = await _prompt(logged_in, window, question)
        assert both in answer and all(text not in answer for text in excluded)
    for query in (
        "上次聊到天文馆和绿伞的原话是什么？",
        "上次聊到天文馆和天文馆的原话是什么？",
        "还记得天文馆和红伞吗？",
        "上次聊到天文馆和红伞，不用给我原话。",
    ):
        answer = await _prompt(logged_in, window, query)
        assert both not in answer and all(text not in answer for text in excluded)
    async with session_scope() as db:
        await db.execute(update(Message).where(Message.text == both).values(retracted_at=func.now()))
    for question in questions:
        answer = await _prompt(logged_in, window, question)
        assert both not in answer and all(text not in answer for text in excluded)


async def test_rollback_does_not_restore_old_raw_views(logged_in: TestEnv, monkeypatch: pytest.MonkeyPatch) -> None:
    await _publish(logged_in, {"memory": {"gist_mode": "off"}})
    async with session_scope() as db:
        original = (await db.scalars(select(ConfigRevision).where(ConfigRevision.state == "published"))).one()
    window = await consolidate(logged_in, monkeypatch)
    client = logged_in.client
    async with session_scope() as db:
        await db.execute(update(Message).where(Message.window_id == window).values(
            created_at=Message.created_at - timedelta(days=7),
        ))
    assert GIST in await _prompt(logged_in, window)
    prior = (await client.get("/v1/memory/graph?part=events")).json()["events"][0]["id"]
    rollback = await client.post("/v1/settings/rollback", json={"to_revision": original.revision})
    assert rollback.status_code == 200, rollback.text
    async with session_scope() as db:
        assert (await db.get_one(ConfigRevision, original.id)).payload == original.payload
        policy = await published_memory_policy(db)
        assert policy.gist_mode == "records" and not policy.can_consolidate
    text = await _prompt(logged_in, window)
    assert RAW not in text and GIST not in text
    assert RAW in await _prompt(logged_in, window, "那天说到旧书店和路灯的原话是什么？")
    for path in ("/v1/memory/graph?part=events", "/v1/memory?view=library"):
        result = await client.get(path)
        assert result.status_code == 200 and RAW not in result.text and GIST not in result.text
    assert (await client.get(f"/v1/memory/graph/events/{prior}")).status_code == 404
    assert RAW in (await client.get("/v1/memory?view=library&records=true")).text
    for mode in ("shadow", "off"):
        body = await _publish(logged_in, {"memory": {"gist_mode": mode}})
        assert body["memory"]["gist_mode"] == "records"
    await _publish(logged_in, {"memory": {"gist_mode": "active"}})
    assert GIST in await _prompt(logged_in, window)


async def test_pause_processing_keeps_existing_gists_and_stops_stale_model_calls(
    logged_in: TestEnv, monkeypatch: pytest.MonkeyPatch,
) -> None:
    await consolidate(logged_in, monkeypatch)
    await start(logged_in)
    work = await latest()
    router = Router()
    async with session_scope() as db:
        count = select(func.count()).select_from(OutboxEvent).where(OutboxEvent.topic == TOPIC)
        before = await db.scalar(count)
    body = await _publish(logged_in, {"memory": {"gist_processing": False}})
    assert body["memory"]["gist_processing"] is False and body["memory"]["gist_mode"] == "active"
    await submit(logged_in, await _new_session(logged_in))
    monkeypatch.setattr(worker, "_MEMORY_ROUTER", router)
    await worker.handle_memory_gist(work)
    assert not router.calls
    async with session_scope() as db:
        assert await db.scalar(count) == before
        assert list(await db.scalars(select(MemoryGist.gist))) == [GIST]
    client = logged_in.client
    graph = (await client.get("/v1/memory/graph?part=events")).json()
    assert graph["total_events"] == 1 and graph["gist_processing"] is False
    for route, action in (("refresh", "retry"), ("refresh", "history"), ("history", "start")):
        assert (await client.post(f"/v1/memory/gists/{route}", json={"action": action})).status_code == 404
    await _publish(logged_in, {"memory": {"gist_processing": True}})
    await worker.handle_memory_gist(work)
    assert len(router.calls) == 1
    async with session_scope() as db:
        assert len(list(await db.scalars(select(MemoryGist.gist)))) == 2
