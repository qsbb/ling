"""Authorization is a choice of recipients and original evidence, independent of account identity."""

from __future__ import annotations

import pytest
from sqlalchemy import select

from ling import worker
from ling.domains.awareness.service import AwarenessService, IsolationMode
from ling.domains.consent.service import ConsentService
from ling.domains.identity.service import IdentityService
from ling.domains.memory.recall import cross_window_grants
from ling.infra.db import session_scope
from ling.infra.models import ActorAccount, ConnectorInstance, MemoryRow
from ling.infra.platform_window import resolve_platform_window
from ling.kernel.pending_reply import projections_current
from tests.integration.test_archive_gists import EARLY, _compile, _job
from tests.integration.test_astrbot_memory_import import (
    BOT_QQ,
    HEADERS,
    NATIVE_HEADERS,
    OWNER_QQ,
    PREFIX,
    _archive,
    _bind,
    _record,
)
from tests.integration.test_memory_policy import _publish
from tests.integration.test_platform_window_identity import _common, _install_slots

pytestmark = pytest.mark.w0_web
ROUTES = "/v1/consents/private-continuity"
OLD = ("onebot-default", "default", "400500600")
NEW = ("onebot-new", "other", BOT_QQ)


async def _private(env, route):
    namespace, instance, receiver = route
    async with session_scope() as db:
        window, _ = await resolve_platform_window(
            db, **_common(env), channel="onebot", reference=f"{namespace}:private:{OWNER_QQ}",
            account=receiver, instance_key=("onebot", instance),
        )
        return window.id


async def _scope(env, grant=True):
    await _install_slots()
    original = await _bind(env)
    await _publish(env, {"memory": {"gist_mode": "active"}})
    first = await _private(env, OLD)
    data = _archive(
        _record("summary", content=EARLY),
        _record("preference", memory_type="user_preference", reality_level="real_user_fact",
                object_kind="user", object_id=OWNER_QQ, content="我喜欢古典吉他课，时间定在周四晚上。"),
    )
    query = "?window_id=" + first
    preview = await env.client.post(PREFIX + "/preview" + query, content=data, headers=HEADERS)
    assert preview.status_code == 200, preview.text
    result = await env.client.post(PREFIX + "/commit" + query, content=data, headers={
        **NATIVE_HEADERS, "X-Ling-Import-Token": preview.json()["confirmation_token"],
    })
    assert result.status_code == 200 and result.json()["imported"] == 2, result.text
    await worker.handle_memory_gist(await _job())
    assert (await _inspect(env, first))[0] == (True, True)
    async with session_scope() as db:
        (await db.get_one(ConnectorInstance, ("onebot", OLD[1]))).enabled = False
        await AwarenessService(db).set_mode(env.subject_id, IsolationMode.continuous)
        if grant:
            await ConsentService(db).grant(subject_id=env.subject_id, scope="memory.cross_device")
    bound = await env.client.post("/v1/accounts/bind", json={
        "connector_instance": NEW[0], "external_account_id": OWNER_QQ, "proof": "admin",
    })
    assert bound.status_code == 200, bound.text
    return original, first, await _private(env, NEW)


async def _inspect(env, window):
    gist, a = await _compile(env, window)
    statement, b = await _compile(env, window, "我的古典吉他课在哪一天？")
    return ("画了一张街景" in gist, "周四晚上" in statement), set(a) | set(b)


async def _preview(env, source, target):
    response = await env.client.get(ROUTES, params={"target": target})
    assert response.status_code == 200, response.text
    view = response.json()
    row = next(item for item in view["sources"] if item["id"] == source)
    return {"source": source, "target": target, "preview": row["preview"],
            "batches": [b["id"] for b in row["batches"]], "enabled": True}


@pytest.mark.parametrize("grant", [False, True])
async def test_new_private_endpoint_does_not_inherit_old_consent(logged_in, grant):
    env = logged_in
    _, source, target = await _scope(env, grant)
    assert (await _inspect(env, target))[0] == (False, False)
    async with session_scope() as db:
        assert source not in await cross_window_grants(db, subject_id=env.subject_id, window_id=target)
        assert target not in await cross_window_grants(db, subject_id=env.subject_id, window_id=source)
    assert (await _inspect(env, source))[0] == (True, True)
    assert (await env.client.put("/v1/consents", json={"scope": "memory.cross_device", "granted": True})).status_code == 200
    assert (await _inspect(env, target))[0] == (False, False)


@pytest.mark.parametrize("stop", ["direction", "grant", "binding", "mode"])
async def test_chosen_import_does_not_grant_reverse_and_revocation_cancels_pending_reply(logged_in, stop):
    env = logged_in
    original, source, target = await _scope(env)
    async with session_scope() as db:
        stamps = dict((await db.execute(select(ActorAccount.id, ActorAccount.updated_at))).all())
    choice = await _preview(env, source, target)
    assert choice["batches"]
    assert (await env.client.put(ROUTES, json={**choice, "batches": []})).status_code == 200
    assert (await _inspect(env, target))[0] == (False, False)
    assert (await env.client.put(ROUTES, json=choice)).status_code == 409
    choice = await _preview(env, source, target)
    approved = await env.client.put(ROUTES, json=choice)
    assert approved.status_code == 200, approved.text
    assert (await env.client.put(ROUTES, json=choice)).json() == approved.json()
    visible, refs = await _inspect(env, target)
    assert visible == (True, True)
    assert {r.partition(":")[0] for r in refs} >= {"archive", "gist"}
    async with session_scope() as db:
        assert dict((await db.execute(select(ActorAccount.id, ActorAccount.updated_at))).all()) == stamps
        assert target not in await cross_window_grants(db, subject_id=env.subject_id, window_id=source)
        assert await projections_current(db, sources=refs, window_id=target, subject_id=env.subject_id)
        if stop == "grant":
            await ConsentService(db).revoke(subject_id=env.subject_id, scope="memory.cross_device")
        elif stop == "binding":
            await IdentityService(db).revoke_account(original)
        elif stop == "mode":
            await AwarenessService(db).set_mode(env.subject_id, IsolationMode.per_window)
    if stop == "direction":
        revoke = await _preview(env, source, target)
        assert (await env.client.put(ROUTES, json={**revoke, "enabled": False, "batches": []})).status_code == 200
        assert (await env.client.put(ROUTES, json=choice)).status_code == 409
    assert (await _inspect(env, target))[0] == (False, False)
    async with session_scope() as db:
        assert not await projections_current(db, sources=refs, window_id=target, subject_id=env.subject_id)
        assert len((await db.scalars(select(MemoryRow))).all()) == 2
    if stop != "binding":
        assert (await _inspect(env, source))[0] == (True, True)


async def test_same_person_multiple_bindings_require_one_explicit_proof(logged_in, monkeypatch):
    from ling.api.routes import memory_import

    env = logged_in
    first = await _bind(env)
    async with session_scope() as db:
        other = await IdentityService(db).bind_account(
            subject_id=env.subject_id, connector_instance=NEW[0], external_account_id=OWNER_QQ, proof="admin",
        )
        second = other.id

    async def namespaces(db, settings):
        return {OLD[0], NEW[0]}

    monkeypatch.setattr(memory_import, "_onebot_namespaces", namespaces)
    data = _archive(_record("summary", content=EARLY))
    choices = await env.client.post(PREFIX + "/preview", content=data, headers=HEADERS)
    assert choices.status_code == 200
    assert {row["id"] for row in choices.json()["bindings"]} == {first, second}
    preview = await env.client.post(PREFIX + "/preview?binding_id=" + second, content=data, headers=HEADERS)
    assert preview.status_code == 200 and preview.json()["binding_namespace"] == NEW[0]
    token = preview.json()["confirmation_token"]
    for selection in ("", "?binding_id=" + first, "?binding_id=" + second):
        result = await env.client.post(PREFIX + "/commit" + selection, content=data, headers={
            **NATIVE_HEADERS, "X-Ling-Import-Token": token,
        })
        if selection.endswith(second):
            assert result.status_code == 200, result.text
        else:
            assert result.status_code == 409, result.text
    async with session_scope() as db:
        item = (await db.scalars(select(MemoryRow))).one()
        assert item.source_account == f"{NEW[0]}:{OWNER_QQ}"
    repeated = await env.client.post(PREFIX + "/preview?binding_id=" + first, content=data, headers=HEADERS)
    assert repeated.json()["duplicates"] == 1


async def test_private_expression_and_clarification_remain_local_and_revision_bound(logged_in):
    from ling.contracts.v1 import Origin
    from ling.domains.relationship.preferences import save_preference
    from ling.domains.relationship.service import RelationshipService
    from ling.infra.models import Message, RelationshipPreference, utcnow

    env = logged_in
    _, source, target = await _scope(env)
    details = "那天我在帮同事整理展板。"
    async with session_scope() as db:
        db.add_all([
            Message(id="requested", role="user", window_id=source, text="咱们约定用一个简称。",
                    sender_subject_id=env.subject_id, sequence=1),
            Message(id="explained", role="user", window_id=source, text=details,
                    sender_subject_id=env.subject_id, sequence=2),
        ])
        await db.flush()
        preference = await save_preference(
            db, actor_id=env.settings.actor_id, subject_id=env.subject_id, scope="private",
            kind="expression", text="青桐街叫作石榴灯", state="active", source_message_id="requested",
        )
        await RelationshipService(db, actor_id=env.settings.actor_id).record_event(
            subject_id=env.subject_id, kind="clarification", origin=Origin.user_statement, note=details,
            occurred_at=utcnow(), turn_id="clarification", source_event_ids=["message:explained"],
            apply_to_projection=False,
        )
    question = "青桐街的简称是什么？后来你怎么理解那一刻？"
    own, refs = await _compile(env, source, question)
    assert "石榴灯" in own and "用户后来的解释" in own and details in own
    rule = {r for r in refs if r.startswith("private_rule:")}
    note = {r for r in refs if r.startswith("private_view:")}
    assert len(rule) == len(note) == 1
    for enabled in (False, True):
        if enabled:
            assert (await env.client.put(ROUTES, json=await _preview(env, source, target))).is_success
        other, _ = await _compile(env, target, question)
        assert "石榴灯" not in other and details not in other

    async with session_scope() as db:
        async def valid(items):
            return await projections_current(db, sources=items, subject_id=env.subject_id, window_id=source)

        assert await valid(rule | note)
        (await db.get_one(RelationshipPreference, preference.id)).text = "青桐街叫作山杏灯"
        await db.flush()
        assert not await valid(rule) and await valid(note)
        (await db.get_one(Message, "explained")).retracted_at = utcnow()
        await db.flush()
        assert not await valid(note)
    after, _ = await _compile(env, source, question)
    assert "山杏灯" in after and "石榴灯" not in after and details not in after
