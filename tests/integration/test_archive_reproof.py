"""Restore selected archived imports without adopting old messages or proofs."""

from __future__ import annotations

import pytest
from sqlalchemy import func, select

from ling.domains.identity import qq_claim
from ling.domains.identity.service import IdentityService, UserView
from ling.infra.db import session_scope
from ling.infra.memory_privacy import verified_archive
from ling.infra.models import (
    ActorAccount,
    MemoryGist,
    MemoryGistBatch,
    MemoryImportForgetMarker,
    MemoryRow,
    User,
    utcnow,
)
from ling.kernel.pending_reply import projections_current
from tests.integration.test_private_continuity import NEW, OWNER_QQ, _inspect, _scope

pytestmark = pytest.mark.w0_web


async def _verify(env):
    async with session_scope() as db:
        user = (await db.scalars(select(User).where(User.subject_id == env.subject_id))).one()
        operator = UserView(user.id, user.username, user.role, env.subject_id, "小竹")
        receiver = qq_claim.Receiver(env.settings.actor_id, NEW[1], NEW[0], NEW[2], 0)
        issued = await qq_claim.issue(db, operator, receiver, OWNER_QQ)
        assert await qq_claim.receive(
            db, receiver, sender=OWNER_QQ, command=issued["command"], platform_id="61041",
            event_time=int(utcnow().timestamp()),
        )
        pending = await qq_claim.find(db, operator, env.settings.actor_id, NEW[1], issued["id"], lock=True)
        return (await qq_claim.confirm(db, pending, receiver))["account_id"]


async def _prepare(env):
    original, source, dest = await _scope(env)
    path = f"/v1/onebot/private-identity/{original}/archive"
    async with session_scope() as db:
        evidence = (await db.execute(select(
            MemoryRow.id, MemoryRow.import_key, MemoryRow.source_account, MemoryRow.import_source, MemoryRow.import_proof,
        ))).all()
        await IdentityService(db).revoke_account(original)
    assert (await _inspect(env, dest))[0] == (False, False)
    before = await env.client.get(path)
    assert before.status_code == 200, before.text
    assert not before.json()["proofs"]
    replacement = await _verify(env)
    response = await env.client.get(path)
    assert response.status_code == 200, response.text
    inventory = response.json()
    assert "街景" not in response.text and "吉他" not in response.text
    assert len(inventory["batches"]) == 1 and inventory["batches"][0]["originals"] == 2
    assert [p["id"] for p in inventory["proofs"]] == [replacement]
    assert dest in [w["id"] for w in inventory["targets"]]
    assert source not in [w["id"] for w in inventory["targets"]]
    args = {"batch": inventory["batches"][0]["id"], "proof": replacement, "target": dest}
    return path, args, evidence


async def _preview(env, path, args):
    response = await env.client.post(path + "/preview", json=args)
    assert response.status_code == 200, response.text
    assert "街景" not in response.text and "吉他" not in response.text
    return response.json()


async def _save(env, path, args):
    proposal = await _preview(env, path, args)
    payload = {**args, "preview": proposal["preview"]}
    response = await env.client.post(path + "/confirm", json=payload)
    assert response.status_code == 200, response.text
    assert (await env.client.post(path + "/confirm", json=payload)).json() == response.json()
    return response.json()


async def _owner_map(client, previous_snapshot=None):
    graph = "/v1/memory/graph"
    page = await client.get(graph, params={"part": "events"})
    assert page.status_code == 200 and "no-store" in page.headers["cache-control"]
    data = page.json()
    events = data["events"]
    assert data["total_events"] == len(events)
    # The first page and the global title index are separate requests. An open
    # map can still present its pre-withdrawal browsing position on the latter.
    snapshot = data["snapshot"]
    stamps = (snapshot,) if previous_snapshot is None else (snapshot, previous_snapshot)
    for stamp in stamps:
        index = await client.get(graph, params={"part": "themes", "atlas": True, "snapshot": stamp})
        assert index.status_code == 200 and "no-store" in index.headers["cache-control"]
        atlas = index.json()
        assert atlas["points"] == [
            [event["id"], event["occurred_start"], event["summary"]] for event in events
        ]
        assert not atlas["themes"]
    return events, snapshot


@pytest.mark.parametrize("end", ["approval", "login", "forget", "consent"])
async def test_reconfirm_preserves_provenance_and_all_withdrawals_apply(logged_in, end):
    env = logged_in
    path, args, evidence = await _prepare(env)
    dest = args["target"]
    assert not (await _owner_map(env.client))[0]
    record = await _save(env, path, {**args, "target": None})
    assert record["segments"] == 0
    async with session_scope() as db:
        assert len((await db.scalars(select(MemoryRow).where(verified_archive(env.subject_id)))).all()) == 2
    assert (await _inspect(env, dest))[0] == (False, False)
    confirmed = await _save(env, path, args)
    assert confirmed["originals"] == 2 and confirmed["segments"] == confirmed["statements"] == 1
    assert (await env.client.get(path)).json()["reviews"][0]["sharing"] is True
    visible, refs = await _inspect(env, dest)
    assert visible == (True, True)
    assert any(r.startswith("private_scope:") for r in refs)
    events, snapshot = await _owner_map(env.client)
    (event,) = events
    assert "街景" in event["summary"]
    detail = "/v1/memory/graph/events/" + event["id"]
    assert (await env.client.get(detail)).status_code == 200
    async with session_scope() as db:
        assert await projections_current(db, subject_id=env.subject_id, window_id=dest, sources=refs)
        assert (await db.execute(select(
            MemoryRow.id, MemoryRow.import_key, MemoryRow.source_account, MemoryRow.import_source, MemoryRow.import_proof,
        ))).all() == evidence
        assert await db.scalar(select(func.count()).select_from(MemoryGist)) == 2
        assert await db.scalar(select(MemoryGistBatch.id).where(
            MemoryGistBatch.window_id == dest, MemoryGistBatch.basis["rebuilt_from"].astext.is_not(None),
        ))
        if end == "login":
            await IdentityService(db).revoke_account(args["proof"])
        if end == "forget":
            for _, key, *_ in evidence:
                db.add(MemoryImportForgetMarker(subject_id=env.subject_id, source_key=key, forgotten_at=utcnow()))
    if end == "approval":
        response = await env.client.delete(path + "/" + confirmed["id"])
        assert response.status_code == 200, response.text
    if end == "consent":
        assert (await env.client.put("/v1/consents", json={
            "scope": "memory.cross_device", "granted": False,
        })).status_code == 200
    assert (await _inspect(env, dest))[0] == (False, False)
    current, _ = await _owner_map(env.client, snapshot)
    # Withdrawing sharing stops recall in the new chat. The owner still has
    # the reviewed source unless its proof or the source itself was withdrawn.
    owner_can_read = end == "consent"
    assert current == (events if owner_can_read else [])
    assert (await env.client.get(detail)).status_code == (200 if owner_can_read else 404)
    async with session_scope() as db:
        assert not await projections_current(db, subject_id=env.subject_id, window_id=dest, sources=refs)


async def test_changed_or_unselected_archive_cannot_inherit_preview(logged_in):
    env = logged_in
    path, args, _ = await _prepare(env)
    proposal = await _preview(env, path, args)
    for changed in ({"proof": "missing"}, {"batch": "other"}, {"target": None}):
        response = await env.client.post(path + "/confirm", json={**args, **changed, "preview": proposal["preview"]})
        assert response.status_code == 409, response.text
    async with session_scope() as db:
        episode = (await db.scalars(select(MemoryRow).where(MemoryRow.kind == "episode"))).one()
        episode.archive_reason = "source_restricted"
    response = await env.client.post(path + "/confirm", json={**args, "preview": proposal["preview"]})
    assert response.status_code == 409
    current = await _save(env, path, args)
    assert current["originals"] == current["statements"] == 1 and not current["segments"]
    assert (await _inspect(env, args["target"]))[0] == (False, True)
    async with session_scope() as db:
        original = (await db.scalars(select(ActorAccount).where(ActorAccount.revoked_at.is_not(None)))).one()
        original.revoked_at = None
        episode = (await db.scalars(select(MemoryRow).where(MemoryRow.kind == "episode"))).one()
        episode.archive_reason = None
    async with session_scope() as db:
        assert list(await db.scalars(select(MemoryRow.kind).where(verified_archive(env.subject_id)))) == ["assertion"]


async def test_exact_spans_are_rebuilt_once_and_retired_after_another_source_only_approval(logged_in):
    from ling.domains.memory.archive_gists import preview
    from ling.infra.gist_privacy import available_batch
    from ling.infra.security import new_id
    from ling.settings.service import published_memory_policy

    env = logged_in
    path, args, _ = await _prepare(env)
    async with session_scope() as db:
        event = (await db.scalars(select(MemoryGist))).one()
        event.evidence = {**event.evidence, "span": [0, 4]}
        db.add(MemoryGist(
            id=new_id("gist"), batch_id=event.batch_id, title="第二段", gist="旧书店的街景",
            evidence={**event.evidence, "span": [4, 8]}, mentioned_at=event.mentioned_at,
        ))
    receipt = await _save(env, path, args)
    assert receipt["segments"] == 2
    async with session_scope() as db:
        policy = await published_memory_policy(db)
        data = await preview(db, env.subject_id, policy, args["target"])
        assert data["eligible"] == 0
        stmt = select(MemoryGist).join(
            MemoryGistBatch, MemoryGistBatch.id == MemoryGist.batch_id,
        ).where(available_batch())
        active = list(await db.scalars(stmt))
        assert sorted(g.evidence["span"] for g in active) == [[0, 4], [4, 8]]
    await _save(env, path, {**args, "target": None})
    async with session_scope() as db:
        assert not await db.scalar(stmt)
    assert (await _inspect(env, args["target"]))[0] == (False, False)


@pytest.mark.parametrize("decision", ["mute", "remove", "mixed"])
async def test_previous_decision_or_unrelated_reference_cannot_be_rebuilt(logged_in, decision):
    from ling.infra.models import MemoryGistDecision

    env = logged_in
    path, args, _ = await _prepare(env)
    async with session_scope() as db:
        batch = (await db.scalars(select(MemoryGistBatch))).one()
        event = (await db.scalars(select(MemoryGist))).one()
        if decision == "mixed":
            event.evidence = {**event.evidence, "title": ["another-source"]}
        else:
            db.add(MemoryGistDecision(
                event_id=event.id, batch_id=batch.id, subject_id=batch.subject_id, window_id=batch.window_id,
                action=decision, through=1, sources=batch.import_ids, changed_at=utcnow(),
            ))
    result = await _save(env, path, args)
    assert result["protected"] == 1 and not result["segments"]
    assert (await _inspect(env, args["target"]))[0] == (False, True)


async def test_import_stamp_must_belong_to_the_matching_account(logged_in):
    env = logged_in
    original, _, _ = await _scope(env)
    async with session_scope() as db:
        other = (await db.scalars(select(ActorAccount).where(
            ActorAccount.id != original, ActorAccount.external_account_id == OWNER_QQ,
        ))).one()
        items = list(await db.scalars(select(MemoryRow).order_by(MemoryRow.id)))
        assert len(items) == 2
        # An equally current proof for the same QQ at another endpoint
        # cannot stand in for the specific binding pinned on the original.
        stamp = int(other.updated_at.timestamp()) * 1_000_000 + other.updated_at.microsecond
        for invalid in (f"{other.id}@{stamp}", None):
            items[0].import_proof = invalid
            await db.flush()
            for scope in (env.subject_id, None):
                visible = list(await db.scalars(select(MemoryRow.id).where(verified_archive(scope))))
                assert visible == [items[1].id]
