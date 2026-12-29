"""Opt-in switch rehearsal using only synthetic exports, loopback dispatch and a scripted model."""

from __future__ import annotations

import asyncio
import json
import os
from pathlib import Path
from statistics import median
from time import perf_counter

import pytest
from sqlalchemy import event, func, select, text

from ling import worker
from ling.domains.memory.gist_store import TOPIC
from ling.infra.db import init_engine, session_scope
from ling.infra.models import (
    DeliveryReceiptRow,
    GroupArrival,
    GroupSource,
    MemoryGist,
    MemoryGistBatch,
    MemoryRow,
    OutboxEvent,
)
from ling.ports.model import ModelChunk
from tests.integration.qq_switch_upgrade import rehearse
from tests.integration.test_archive_gists import HISTORY
from tests.integration.test_archive_processing import _request
from tests.integration.test_astrbot_import_scale import _line
from tests.integration.test_astrbot_memory_import import (
    BOT_QQ,
    GROUP_ID,
    HEADERS,
    NATIVE_HEADERS,
    OWNER_QQ,
    PREFIX,
    _bind,
    _group_record,
    _record,
)
from tests.integration.test_group_directory import _pair
from tests.integration.test_group_routing import _bot, _in
from tests.integration.test_memory_gists import Router
from tests.integration.test_memory_policy import _publish
from tests.integration.test_private_continuity import OLD, _private
from tests.regression.chat_fixture import ScriptedProvider, install_provider

pytestmark = [
    pytest.mark.w0_web,
    pytest.mark.skipif(os.environ.get("LING_RUN_IMPORT_SCALE") != "1", reason="opt-in switch rehearsal"),
]
GROUPS = 29_460
TOTAL = GROUPS + 184


def _export(file: Path) -> None:
    with file.open("wb") as output:
        output.write(_line({"format": "ling-astrbot-memory-jsonl", "version": 1, "bot_qq": BOT_QQ, "owner_qq": OWNER_QQ}))
        group = _group_record()
        for i in range(GROUPS):
            output.write(_line({**group, "id": f"group-{i}", "content": f"读书群合成借阅记录第 {i} 卷"}))
        for i in range(111):
            output.write(_line(_record(f"short-{i}", content=f"合成短篇 {i}，到河边给老桥拍了一张照片。")))
        for i in range(72):
            body = "\n".join(
                f"第{i}天，第{j}站。" + "去广场看了露天电影，回家路上顺便买了早餐。" * 5
                for j in range(3 + (i < 2))
            )
            output.write(_line(_record(f"long-{i}", content=body)))
        output.write(_line(_record(
            "fact", memory_type="user_preference", reality_level="real_user_fact",
            object_kind="user", object_id=OWNER_QQ, content="我喜欢古典吉他课，时间定在周四晚上。",
        )))


class _Sections(Router):
    async def stream(self, config, *, profile, messages, **kwargs):
        self.result = {k: "第" + k + "站" for k in json.loads(messages[1].content)["summary"]}
        async for chunk in super().stream(config, profile=profile, messages=messages, **kwargs):
            yield chunk


async def _jobs(field: str):
    async with session_scope() as db:
        return list(await db.scalars(select(OutboxEvent.payload).where(
            OutboxEvent.topic == TOPIC, OutboxEvent.payload[field].is_not(None),
        ).order_by(OutboxEvent.created_at)))


async def _convert(env, window, router):
    start = perf_counter()
    for job in await _jobs("imports"):
        await worker.handle_memory_gist(job)
    async with session_scope() as db:
        assert await db.scalar(select(func.count()).select_from(MemoryGist)) == 111
    assert not router.calls
    req = await _request(env, window)
    response = await env.client.post(HISTORY, json=req)
    assert response.status_code == 200, response.text
    run = response.json()["run"]
    for step in range(73):
        await worker.handle_memory_gist({"sweep": run, "step": step})
        state = (await env.client.get(HISTORY)).json()
        if state["state"] == "complete":
            break
    assert state["state"] == "complete" and state["queued"] == 72, state
    jobs = await _jobs("batch_id")
    assert len(jobs) == 72
    for job in jobs:
        await worker.handle_memory_gist(job)
    await worker.handle_memory_gist(jobs[0])
    assert len(router.calls) == 72
    async with session_scope() as db:
        rows = (await db.execute(select(
            MemoryGistBatch.import_ids, MemoryGistBatch.sealed, func.count(MemoryGist.id),
        ).join(MemoryGist).group_by(MemoryGistBatch.id))).all()
        assert len(rows) == len({r.import_ids[0] for r in rows}) == 183
        assert all(r.sealed and len(r.import_ids) == 1 for r in rows)
        assert sum(r[2] for r in rows) == 329
    print(f"QQ-SCALE 329 gists {perf_counter() - start:.3f}s", flush=True)


async def _traffic(env, primary, secondary):
    async def answer(request):
        body = json.dumps({"respond": True, "length": "normal", "reason": "想参与"})
        yield ModelChunk(delta=body if request.profile == "dialogue.group" else "我看到啦。")
        yield ModelChunk(done=True, finish_reason="stop")

    install_provider(env, ScriptedProvider(answer))
    first, sender = _bot(False)
    second, mirror = _bot(True)
    request = "[CQ:at,qq=100002] 看到了吗"
    received = await asyncio.gather(_in(env, first, 5489, request), _in(env, second, 5489, request))
    assert received[0]["decision"] == "record_only" and received[1]["decision"] != "record_only"
    assert not sender.sent and len([r for r in mirror.sent if r["action"] == "send_group_msg"]) == 1
    async with session_scope() as db:
        rows = (await db.execute(select(GroupArrival.window_id, GroupArrival.admitted).where(
            GroupArrival.native_id == "5489",
        ))).all()
        assert set(rows) == {(primary, False), (secondary, True)}
        receipts = list(await db.scalars(select(DeliveryReceiptRow).where(
            DeliveryReceiptRow.platform_message_id == "9001",
        )))
        assert len(receipts) == 1 and receipts[0].state == "delivered", [r.state for r in receipts]


async def test_switch_replay_and_authorized_group_pages(logged_in, tmp_path, monkeypatch):
    env = logged_in
    _, primary, secondary = await _pair(env)
    await _bind(env)
    await _publish(env, {"memory": {"gist_mode": "active"}})
    window = await _private(env, OLD)
    router = _Sections()
    monkeypatch.setattr(worker, "_MEMORY_ROUTER", router)
    archive = tmp_path / "synthetic.jsonl"
    _export(archive)

    async def upload(phase, token=None):
        async def chunks():
            with archive.open("rb") as handle:
                while part := handle.read(65_536):
                    yield part

        headers = {**(NATIVE_HEADERS if token else HEADERS), "Content-Length": str(archive.stat().st_size)}
        if token:
            headers["X-Ling-Import-Token"] = token
        start = perf_counter()
        response = await env.client.post(
            f"{PREFIX}/{phase}?include_group=true&window_id={window}", headers=headers, content=chunks(),
        )
        assert response.status_code == 200, response.text[:1024]
        print(f"QQ-SCALE {phase} {perf_counter() - start:.3f}s", flush=True)
        return response.json()

    report = await upload("preview")
    assert report["accepted"] == TOTAL and report["needs_model"] == 72, str(report)[:600]
    token = report["confirmation_token"]
    result = await upload("commit", token)
    assert result["imported"] == TOTAL
    replay = await upload("preview")
    assert replay["accepted"] == 0 and replay["duplicates"] == TOTAL
    await _convert(env, window, router)
    async with session_scope() as db:
        assert await db.scalar(select(func.count()).select_from(MemoryRow)) == TOTAL
        gid = (await db.scalars(select(GroupSource.group_id).where(
            GroupSource.reference == f"onebot-default:group:{GROUP_ID}",
        ))).one()
        originals = list(await db.scalars(select(MemoryRow.id).where(
            MemoryRow.visibility == "group_scope",
        ).order_by(MemoryRow.created_at.desc(), MemoryRow.id.desc())))
        assert len(originals) == GROUPS
        hidden = originals.pop(100)
        (await db.get_one(MemoryRow, hidden)).retracted = True
    async with session_scope() as db:
        await db.execute(text("ANALYZE memories"))
    from tests.integration.test_archive_gists import _compile

    for query, marker in (
        ("我的古典吉他课在哪一天？", "周四晚上"),
        ("还记得去河边给老桥拍照片吗？", "给老桥拍了一张照片"),
    ):
        for sample in ("first", "repeat"):
            started = perf_counter()
            prompt, _ = await _compile(env, window, query)
            print(f"QQ-SCALE private prompt {sample} {perf_counter() - started:.3f}s", flush=True)
            assert marker in prompt and "合成借阅记录" not in prompt
    await asyncio.gather(_pages(env, gid, originals), _traffic(env, primary, secondary))
    again = await upload("commit", token)
    assert again["imported"] == 0 and again["duplicates"] == TOTAL
    async with session_scope() as db:
        assert (await db.get_one(MemoryRow, hidden)).retracted
        assert await db.scalar(select(func.count()).select_from(MemoryGist)) == 329
    await rehearse(env, TOTAL)


async def _pages(env, gid, expected):
    engine = init_engine(env.settings)
    timings = []
    samples = {}
    selects = []

    def trace(conn, cursor, statement, parameters, context, executemany):
        if statement.lstrip().upper().startswith(("WITH", "SELECT")):
            selects.append((statement, parameters))

    async def check(offset):
        selects.clear()
        start = perf_counter()
        response = await env.client.get("/v1/memory", params={
            "source": "astrbot", "view": "library", "object_id": gid, "offset": offset, "limit": 200,
        })
        timings.append(perf_counter() - start)
        assert response.status_code == 200, response.text[:600]
        body = response.json()
        assert body["total"] == len(expected)
        assert body["has_more"] == (offset + 200 < len(expected))
        assert [r["memory_id"] for r in body["memories"]] == expected[offset:offset + 200]
        queries = [q for q in selects if "library_matches" in q[0]]
        assert len(queries) == 1
        if offset in (0, len(expected) // 200 * 200):
            samples[len(timings)] = queries[0]
            print(f"QQ-SCALE offset={offset} {timings[-1]:.3f}s selects={len(selects)}", flush=True)
        if offset > 0:
            assert len(selects) < 200  # no per-row permission lookups

    event.listen(engine.sync_engine, "before_cursor_execute", trace)
    try:
        await check(0)
        for offset in range(0, len(expected), 200):
            await check(offset)
    finally:
        event.remove(engine.sync_engine, "before_cursor_execute", trace)
    print(f"QQ-SCALE {len(timings) - 1} pages median={median(timings[1:]):.3f}s max={max(timings[1:]):.3f}s")
    async with engine.connect() as connection:
        await connection.exec_driver_sql("SET LOCAL jit = off")
        for n, (sql, args) in samples.items():
            plan = (await connection.exec_driver_sql("EXPLAIN (ANALYZE, BUFFERS, FORMAT JSON) " + sql, args)).scalar()
            if isinstance(plan, str):
                plan = json.loads(plan)
            nodes = [plan[0]["Plan"]]
            for node in nodes:
                nodes.extend(node.get("Plans", []))
            lookups = [node["Actual Loops"] for node in nodes if node.get("Relation Name") == "actor_accounts"]
            assert max(lookups) == 1, lookups
            used = [(node["Node Type"], node["Relation Name"], node["Actual Loops"])
                    for node in nodes if node.get("Relation Name") and node["Actual Loops"]]
            print("QQ-PLAN", n, plan[0]["Execution Time"], plan[0]["Planning Time"], used, flush=True)
