"""Optional owner-HTTP/PostgreSQL benchmark. No wall-clock assertions or production input."""

from __future__ import annotations

import hashlib
import json
import os
from collections.abc import AsyncIterator
from pathlib import Path
from time import perf_counter

import pytest
from sqlalchemy import func, select, text

from ling.infra.db import session_scope
from ling.infra.models import EntityRow, MemoryEntityRow, MemoryRow, Window
from tests.integration.conftest import TestEnv
from tests.integration.test_astrbot_memory_import import (
    BOT_QQ,
    GROUP_ID,
    HEADERS,
    OWNER_QQ,
    PREFIX,
    _bind,
    _group_record,
)

pytestmark = [
    pytest.mark.w0_web,
    pytest.mark.skipif(os.environ.get("LING_RUN_IMPORT_SCALE") != "1", reason="opt-in scale measurement"),
]


def _line(item: dict) -> bytes:
    return (json.dumps(item, ensure_ascii=False, separators=(",", ":")) + "\n").encode()


def _generate(path: Path, count: int, extra: int, prefix: str) -> None:
    group = _group_record()
    sequence = 0
    with path.open("wb") as out:
        out.write(_line({"format": "ling-astrbot-memory-jsonl", "version": 1, "bot_qq": BOT_QQ, "owner_qq": OWNER_QQ}))
        for i in range(count):
            names, refs = [], []
            for _ in range(1 + (i < extra)):
                person = sequence % 667
                name, ref = f"测试群友{person:03}", f"{prefix}-evt-{sequence}"
                sequence += 1
                names.append(name)
                refs.append(ref)
                out.write(_line({"record_type": "timeline", "data": {
                    "id": ref, "scope": "group", "session_id": group["session_id"],
                    "subject_id": str(40_000_000 + person), "object_id": GROUP_ID, "event_type": "user_message",
                    "metadata": {"owner_bot_id": BOT_QQ, "platform": "aiocqhttp",
                                 "sender_name": name, "source_group_id": GROUP_ID},
                }}))
            out.write(_line({**group, "id": f"{prefix}:{i}", "source_event_ids": refs,
                             "content": "、".join(names) + f"聊起合成日程 {i}"}))


async def test_group_archive_cold_replay_and_analyzed_library(logged_in: TestEnv, tmp_path: Path) -> None:
    """Run on both revisions; compare elapsed time and review the same normalized evidence checksum."""
    count, extra = 28_879, 5_390
    big, small = tmp_path / "large.jsonl", tmp_path / "delta.jsonl"
    _generate(big, count, extra, "m")
    _generate(small, 128, 25, "d")
    await _bind(logged_in)

    async def post(label: str, file: Path, phase: str, token: str | None = None) -> dict:
        async def body() -> AsyncIterator[bytes]:
            with file.open("rb") as stream:
                while part := stream.read(65_536):
                    yield part
        headers = {**HEADERS, "Content-Length": str(file.stat().st_size)}
        if token:
            headers["X-Ling-Import-Token"] = token
        start = perf_counter()
        response = await logged_in.client.post(
            f"{PREFIX}/{phase}?include_group=true", content=body(), headers=headers,
        )
        assert response.status_code == 200, response.text
        print(f"IMPORT-SCALE {label} {perf_counter() - start:.3f} s")
        return response.json()

    assert (await post("128 on empty", small, "preview"))["accepted"] == 128
    report = await post("fresh preview", big, "preview")
    assert (report["accepted"], report["speaker_links"]) == (count, count + extra)
    token = report["confirmation_token"]
    receipt = await post("fresh commit", big, "commit", token)
    assert (receipt["imported"], receipt["speaker_links"]) == (count, count + extra)
    assert (await post("128 on populated", small, "preview"))["accepted"] == 128

    async def check_replay(stage: str) -> None:
        review = await post(stage + " preview", big, "preview")
        assert (review["accepted"], review["duplicates"], review["speaker_links"]) == (0, count, 0)
        assert review["confirmation_token"] is None
        replay = await post(stage + " commit", big, "commit", token)
        assert (replay["imported"], replay["duplicates"], replay["speaker_links"]) == (0, count, 0)

    await check_replay("immediate replay")
    async with session_scope() as session:
        rows = [await session.scalar(select(func.count()).select_from(t)) for t in (MemoryRow, MemoryEntityRow, EntityRow)]
        assert rows == [count, 2 * count + extra, 668]
        # The original fixture predates account-scoped windows with random row IDs.
        # Verify every memory's actual destination before normalizing that one ID.
        ref = f"onebot-default:group:{GROUP_ID}"
        window_id = (await session.scalars(select(MemoryRow.source_window_id).distinct())).one()
        assert window_id is not None
        window = await session.get(Window, window_id)
        assert window is not None
        assert window.actor_id == logged_in.settings.actor_id and window.subject_id == logged_in.subject_id
        assert window.channel == "onebot" and window.visibility == "group_scope"
        assert window.connector_window_ref == ref and window.platform_account_ref == BOT_QQ
        assert window.origin_status == "unknown" and window.historical_parent_id is None
        legacy_id = "win_as_" + hashlib.sha256(f"{window.actor_id}:{ref}".encode()).hexdigest()[:24]
        facts = select(
            MemoryRow.import_key, MemoryRow.text, MemoryRow.visibility, MemoryRow.source_visibility,
            MemoryRow.source_window_id, MemoryEntityRow.role, MemoryEntityRow.source_reference,
            MemoryEntityRow.source_label, EntityRow.source_key,
        ).join(MemoryEntityRow, MemoryEntityRow.memory_id == MemoryRow.id).join(
            EntityRow, EntityRow.id == MemoryEntityRow.entity_id,
        ).order_by(MemoryRow.import_key, EntityRow.source_key)
        digest = hashlib.sha256()
        async for row in (await session.stream(facts)):
            assert row.source_window_id == window_id
            values = row._asdict()
            values["source_window_id"] = legacy_id
            if row.role == "with":
                assert row.source_key == f"group:{window_id}"
                values["source_key"] = f"group:{legacy_id}"
            digest.update((json.dumps(list(values.values()), ensure_ascii=False) + "\n").encode())
        # From the pre-optimization implementation with this synthetic corpus.
        assert digest.hexdigest() == "81c6a41d7c829cafe4fee94c4b8524fee85f10c74775d029e9081cf538e6be93"
        for table in ("memories", "memory_entities", "entities"):
            await session.execute(text(f"ANALYZE {table}"))
    assert (await post("128 analyzed", small, "preview"))["accepted"] == 128
    await check_replay("analyzed replay")


async def test_private_summaries_recall_rare_cues_without_linking_boilerplate(logged_in: TestEnv, monkeypatch) -> None:
    """A full LivingMemory export contains repeated templates and a few useful anchors."""
    from datetime import timedelta

    from sqlalchemy import update

    from ling import worker
    from ling.infra.models import Message, OutboxEvent, utcnow
    from tests.integration.test_archive_gists import EARLY, GRAPH, HISTORY
    from tests.integration.test_astrbot_archives import _commit, _lm, _lm_row, _preview
    from tests.integration.test_memory_gist_retrieval import render
    from tests.integration.test_memory_gists import GIST, consolidate

    env, count = logged_in, 5_000
    await _bind(env)
    window = await consolidate(env, monkeypatch)
    async with session_scope() as db:
        await db.execute(update(Message).values(created_at=Message.created_at - timedelta(days=7)))

    def record(i: int) -> dict:
        stamp = (utcnow() - timedelta(minutes=count - i, days=23)).isoformat()
        body = f"记下一件小事，给窗台上的小花浇水。编号{i}。"
        if i == 0:
            body = EARLY
        if i == 1:
            body = "记下一件小事，拍摄了白头鹎展翅的照片，第一次用手动对焦。"
        return _lm_row(i + 1, body, storage_created_at=stamp, metadata={"status": "active", "create_time": stamp})

    data = _lm(*(record(i) for i in range(count)))
    preview = await _preview(env, data)
    assert preview["accepted"] == count and preview["window_id"] == window
    receipt = await _commit(env, data, preview)
    assert receipt["queued"] == count
    replay = await _preview(env, data)
    assert replay["duplicates"] == count and not replay["confirmation_token"]
    async with session_scope() as db:
        tasks = list(await db.scalars(select(OutboxEvent.payload).where(
            OutboxEvent.payload["imports"].is_not(None),
        )))
    for task in tasks:
        await worker.handle_memory_gist(task)
    async with session_scope() as db:
        for table in ("memories", "memory_gists", "memory_gist_batches"):
            await db.execute(text(f"ANALYZE {table}"))
    assert (await env.client.get(HISTORY)).json()["imports"]["covered"] == count
    for question, expected in (
        ("还记得银杏树下的蓝色铅笔吗？", [EARLY, GIST]),
        ("还记得那次拍摄白头鹎展翅的照片吗？", ["手动对焦"]),
    ):
        result, prompt = await render(env, window, question)
        print("IMPORT-SCALE private recall ms", round(result.meta["recall_ms"]))
        assert all(term in prompt for term in expected) and "浇水" not in prompt
    graph = (await env.client.get(GRAPH, params={"part": "events", "limit": 100})).json()
    assert graph["total_events"] == count + 1
    [theme] = (await env.client.get(GRAPH, params={"part": "themes"})).json()["themes"]
    assert theme["summary"] == "旧书店"
    [story] = (await env.client.get("/v1/memory/gists", params={"q": "白头鹎"})).json()["items"]
    result = await env.client.get(f"/v1/memory/gists/{story['id']}", params={"revision": story["revision"]})
    assert result.status_code == 200 and not result.json().get("related")
