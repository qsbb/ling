"""按账号拆分的 HTTP 契约、记录归属和事务边界。"""

from __future__ import annotations

import asyncio

import pytest
from sqlalchemy import select, text

from ling.domains.identity.service import IdentityService
from ling.domains.memory.entities import EntityService
from ling.infra.db import independent_session_scope, session_scope
from ling.infra.models import (
    ActorAccount,
    EntityRow,
    MemoryEntityRow,
    MemoryRow,
    Subject,
    utcnow,
)
from tests.integration.conftest import TestEnv

PATH = "/v1/accounts/subjects"
SPLIT = f"{PATH}/branch/unmerge"
PRIMARY = "first:100200300"
MOVED = {"parent-note", "root-note", "withdrawn", "group-a", "group-b"}


async def _seed(env: TestEnv) -> None:
    async with session_scope() as session:
        session.add_all(Subject(id=key) for key in ("branch", "parent", "sibling", "other"))
        await session.flush()
        identity = IdentityService(session)
        for person, instance, number, proof in (
            ("branch", "first", "100200300", "admin"),
            ("branch", "second", "100200301", "pending"),
            ("branch", "first", "100200302", "proven"),
            ("sibling", "second", "100200300", "proven"),
            ("other", "first", "100200303", "proven"),
        ):
            account = await identity.bind_account(
                subject_id=person, connector_instance=instance, external_account_id=number, proof=proof,
            )
            if number == "100200302":
                await identity.revoke_account(account.id)

    for source, target in (("branch", "parent"), ("sibling", "parent"), ("parent", env.subject_id)):
        result = await env.client.post(f"{PATH}/merge", json={"source_id": source, "target_id": target})
        assert result.status_code == 200, result.text
        assert result.json()["moved"] == 0

    async with session_scope() as session:
        for key, owner, origin in (
            ("already-home", "branch", PRIMARY),
            ("parent-note", "parent", PRIMARY),
            ("root-note", env.subject_id, PRIMARY),
            ("withdrawn", env.subject_id, PRIMARY),
            ("group-a", env.subject_id, PRIMARY),
            ("group-b", env.subject_id, "second:100200301"),
            ("other-instance", env.subject_id, "second:100200300"),
            ("revoked", env.subject_id, "first:100200302"),
            ("unrelated", "other", "first:100200303"),
            ("missing", env.subject_id, None),
            ("incomplete", env.subject_id, "first:"),
            ("no-instance", env.subject_id, "100200300"),
            ("prefix", env.subject_id, PRIMARY + "0"),
        ):
            group = key in {"group-a", "group-b"}
            scope = "group_scope" if group else "window_private"
            window = key if group else "private"
            session.add(MemoryRow(
                id=key, subject_id=owner, source_account=origin, kind="assertion",
                text=key, origin="user_statement", source_event_ids=[f"message:{key}"],
                source_window_id=window, source_visibility=scope, visibility=scope,
                retracted=key == "withdrawn", retracted_at=utcnow() if key == "withdrawn" else None,
                import_source={"group_id": "100200400", "group_name": key} if group else None,
            ))
            if group:
                session.add(EntityRow(
                    id=key, name=key, kind="group", source_key=f"group:{key}",
                    subject_id=owner, aliases=["只能留在原主体的别名"],
                ))
                session.add(MemoryEntityRow(
                    memory_id=key, entity_id=key, record_type="memory", role="with",
                    source_reference=f"message:{key}", source_label=key,
                ))
        # 同 ID 的经历与未移动的记忆，不能被按实体或按 ID 一并搬走。
        session.add(MemoryEntityRow(memory_id="group-a", entity_id="group-a", record_type="experience"))
        session.add(MemoryEntityRow(memory_id="other-instance", entity_id="group-b", record_type="memory"))


async def _read():
    async with independent_session_scope() as session:
        parents = {r.id: r.merged_into for r in await session.scalars(select(Subject))}
        accounts = {r.id: (r.subject_id, r.connector_instance, r.external_account_id, r.proof,
                           r.consent_revision, r.revoked_at)
                    for r in await session.scalars(select(ActorAccount))}
        notes = {r.id: (r.subject_id, r.source_account, r.source_window_id, r.source_visibility,
                        r.visibility, r.retracted, r.retracted_at, r.text, r.source_event_ids, r.import_source)
                 for r in await session.scalars(select(MemoryRow))}
        links = {(r.memory_id, r.record_type, r.entity_id, r.role, r.source_reference, r.source_label)
                 for r in await session.scalars(select(MemoryEntityRow))}
        entities = {r.id: (r.subject_id, r.source_key, r.aliases) for r in await session.scalars(select(EntityRow))}
    return parents, accounts, notes, links, entities


@pytest.mark.parametrize("fail_first", [False, True])
async def test_return_exact_sources_or_rollback_then_retry(logged_in: TestEnv, monkeypatch, fail_first):
    await _seed(logged_in)
    before = await _read()
    parents, accounts, notes, links, entities = before
    assert parents["branch"] == "parent" and parents["parent"] == logged_in.subject_id

    if fail_first:
        rehome = EntityService.rehome_memory_objects
        observed = set()

        async def interrupt(self, *, subject_id, memory_ids):
            await rehome(self, subject_id=subject_id, memory_ids=memory_ids)
            observed.update(memory_ids)
            assert await _read() == before
            raise ValueError("归位中断")

        with monkeypatch.context() as patch:
            patch.setattr(EntityService, "rehome_memory_objects", interrupt)
            failed = await logged_in.client.post(SPLIT)
        assert failed.status_code == 422 and "归位中断" in failed.text
        assert observed == MOVED
        assert await _read() == before

    result = await logged_in.client.post(SPLIT)
    assert result.status_code == 200, result.text
    assert result.json() == {
        "source_id": "branch", "was_merged_into": "parent", "restored_memories": len(MOVED),
    }
    after = await _read()
    owners, bindings, restored, new_links, new_entities = after
    assert owners == parents | {"branch": None}
    assert bindings == accounts
    assert {key for key in notes if notes[key] != restored[key]} == MOVED
    assert restored == notes | {key: ("branch", *notes[key][1:]) for key in MOVED}
    assert {key: new_entities[key] for key in entities} == entities
    targets = {key: eid for eid, (owner, key, _) in new_entities.items() if owner == "branch"}
    assert set(targets) == {"group:group-a", "group:group-b"}
    assert set(new_entities) == set(entities) | set(targets.values())
    expected_links = links.copy()
    for group in ("group-a", "group-b"):
        new_id = targets[f"group:{group}"]
        aliases = new_entities[new_id][2]
        assert group in aliases and "只能留在原主体的别名" not in aliases
        evidence = ("with", f"message:{group}", group)
        expected_links.remove((group, "memory", group, *evidence))
        expected_links.add((group, "memory", new_id, *evidence))
    assert new_links == expected_links

    repeated = await logged_in.client.post(SPLIT)
    assert repeated.status_code == 200
    assert repeated.json() == {"source_id": "branch", "restored_memories": 0}
    assert (await logged_in.client.post(f"{PATH}/unknown/unmerge")).status_code == 422
    assert await _read() == after


async def _split_during_write(env: TestEnv, writer):
    request = asyncio.create_task(env.client.post(SPLIT))
    try:
        async with asyncio.timeout(10):
            while not await writer.scalar(text(
                "SELECT EXISTS (SELECT FROM pg_locks WHERE NOT granted "
                "AND pg_backend_pid() = ANY(pg_blocking_pids(pid)))"
            )):
                assert not request.done(), "拆分没有等待并发写入释放锁"
                await asyncio.sleep(0.01)
            await writer.commit()
            return await request
    finally:
        if not request.done():
            request.cancel()
            await asyncio.gather(request, return_exceptions=True)


async def test_changed_parent_while_waiting_must_reject_split(logged_in: TestEnv) -> None:
    await _seed(logged_in)
    before = await _read()
    async with session_scope() as writer:
        await IdentityService(writer).merge_subjects("branch", "other")
        response = await _split_during_write(logged_in, writer)
    assert response.status_code == 422 and "身份归属已变化" in response.text
    assert await _read() == (before[0] | {"branch": "other"}, *before[1:])


async def test_recheck_a_concurrent_revocation_before_returning_records(logged_in: TestEnv) -> None:
    await _seed(logged_in)
    parents, _, notes, links, entities = await _read()
    async with session_scope() as writer:
        account = await writer.scalar(select(ActorAccount).where(
            ActorAccount.subject_id == "branch", ActorAccount.external_account_id == "100200301",
        ))
        await IdentityService(writer).revoke_account(account.id)
        response = await _split_during_write(logged_in, writer)
    assert response.status_code == 200 and response.json()["restored_memories"] == len(MOVED) - 1
    owners, bindings, restored, new_links, new_entities = await _read()
    assert owners == parents | {"branch": None}
    assert bindings[account.id][-1] is not None
    assert restored == notes | {key: ("branch", *notes[key][1:]) for key in MOVED - {"group-b"}}
    assert {r for r in new_links if r[0] == "group-b"} == {r for r in links if r[0] == "group-b"}
    assert new_entities["group-b"] == entities["group-b"]


async def test_split_with_no_active_accounts_keeps_every_record(logged_in: TestEnv) -> None:
    await _seed(logged_in)
    async with session_scope() as session:
        identity = IdentityService(session)
        for row in await identity.list_accounts("branch"):
            if row.revoked_at is None:
                await identity.revoke_account(row.id)
    before = await _read()
    response = await logged_in.client.post(SPLIT)
    assert response.status_code == 200
    assert response.json() == {
        "source_id": "branch", "was_merged_into": "parent", "restored_memories": 0,
    }
    assert await _read() == (before[0] | {"branch": None}, *before[1:])


async def test_preview_bounds_and_stale_account_reject_change_before_any_write(logged_in):
    env = logged_in
    await _seed(env)
    before = await _read()
    response = await env.client.get(f"{PATH}/branch/impact")
    assert response.status_code == 200 and "no-store" in response.headers["cache-control"]
    plan = response.json()
    assert plan["action"] == "split" and plan["target_id"] == "parent"
    assert plan["accounts"] == 2 and plan["pending"] == 1 and plan["restored_memories"] == len(MOVED)
    assert not any(key in response.text for key in MOVED)
    assert await _read() == before
    async with session_scope() as db:
        await IdentityService(db).bind_account(
            subject_id="branch", connector_instance="third", external_account_id="123456789", proof="admin",
        )
    newer = await _read()
    split = await env.client.post(SPLIT, headers={"If-Match": f'"{plan["revision"]}"'})
    assert split.status_code == 409 and await _read() == newer
    updated = (await env.client.get(f"{PATH}/branch/impact")).json()
    assert updated["accounts"] == 3
    split = await env.client.post(SPLIT, headers={"If-Match": f'"{updated["revision"]}"'})
    assert split.status_code == 200 and split.json()["restored_memories"] == updated["restored_memories"]
    params = {"target_id": "other"}
    merge = (await env.client.get(f"{PATH}/branch/impact", params=params)).json()
    assert merge["action"] == "merge" and merge["restored_memories"] == merge["revoked_paths"] == 0
    wrong = await env.client.post(f"{PATH}/merge", json={"source_id": "branch", "target_id": "parent"},
                                  headers={"If-Match": f'"{merge["revision"]}"'})
    assert wrong.status_code == 409
    merged = await env.client.post(f"{PATH}/merge", json={"source_id": "branch", **params},
                                   headers={"If-Match": f'"{merge["revision"]}"'})
    assert merged.status_code == 200 and merged.json()["moved"] == 0
    assert (await _read())[1] == newer[1]
