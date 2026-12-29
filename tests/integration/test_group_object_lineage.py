"""Project authorized group objects at the original message interval, with no renaming."""

import pytest
from sqlalchemy import select

from ling.domains.memory.entities import EntityService
from ling.infra.db import session_scope
from ling.infra.group_identity import correct
from ling.infra.models import EntityRow, GroupIdentity, GroupSource, MemoryRow, Message, utcnow
from tests.integration.test_group_directory import _add, _pair
from tests.integration.test_memory_object_evidence import _objects, _records

pytestmark = pytest.mark.w0_web


async def test_object_and_library_resolve_actual_group_intervals(logged_in):
    env = logged_in
    gid, a, b = await _pair(env)
    names = {a: "春季画室", b: "冬季画室"}
    original = {}
    for index, wid in enumerate((a, b, a)):
        text = f"第{index}次画展"
        mid = await _add(env, wid, text, utcnow())
        async with session_scope() as db:
            record = MemoryRow(id=f"m{index}", subject_id=env.subject_id, kind="assertion", text=text,
                               source_message_id=mid, source_event_ids=["message:" + mid],
                               visibility="group_scope", source_visibility="group_scope",
                               origin="verified_source", source_window_id=wid)
            db.add(record)
            entities = EntityService(db)
            entity = await entities.upsert_group(
                subject_id=env.subject_id, window_id=wid, group_id="97888", display_name=names[wid],
            )
            await entities.link(memory_id=record.id, entity_id=entity.id, role="with")
            original[wid] = entity.id
            if index == 0:
                first = (await db.get_one(Message, mid)).sequence
    assert original[a] != original[b]
    objects = await _objects(env)
    assert [(o["entity_id"], o["count"]) for o in objects] == [(gid, 3)]
    assert set(names.values()) <= set(objects[0]["aliases"]) | {objects[0]["name"]}
    assert {r["text"] for r in await _records(env, object_id=gid)} == {f"第{i}次画展" for i in range(3)}
    # A link saved before the upgrade remains a route to the exact account's originals.
    assert len(await _records(env, object_id=original[a])) == 2
    async with session_scope() as db:
        source = await db.scalar(select(GroupSource).where(GroupSource.window_id == a))
        assert await correct(db, group=await db.get_one(GroupIdentity, gid), source_id=source.id,
                             subject=env.subject_id, start=first, end=first, excluded=True)
        assert set(await db.scalars(select(EntityRow.id))) == set(original.values())
    split = {o["entity_id"]: o["count"] for o in await _objects(env)}
    assert split[gid] == 2 and sum(split.values()) == 3
    assert {r["text"] for r in await _records(env, object_id=gid)} == {"第1次画展", "第2次画展"}
    async with session_scope() as db:
        (await db.get_one(MemoryRow, "m1")).retracted = True
    visible = next(o for o in await _objects(env) if o["entity_id"] == gid)
    assert visible["count"] == 1 and "冬季画室" not in str(visible)
