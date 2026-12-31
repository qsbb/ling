"""A private proof must belong to the login, the QQ sender and the actual bot."""

from __future__ import annotations

import asyncio
import json
from datetime import timedelta

import httpx
import pytest
from sqlalchemy import func, select

from ling.domains.identity.service import IdentityService
from ling.infra.db import session_scope
from ling.infra.models import ActorAccount, Message, Subject, Window, utcnow
from tests.integration.test_onebot_loop import (
    CFG,
    GROUP,
    QQ_USER,
    FakeOneBot,
    _event_body,
    _install,
    _post,
    _simulate_send_intervals,
)

pytestmark = pytest.mark.w0_web

CLAIMS = "/v1/onebot/instances/default/private-claims"


class Peer(FakeOneBot):
    account = CFG.self_id

    async def handler(self, request: httpx.Request):
        if request.url.path.endswith("/get_login_info"):
            return httpx.Response(200, json={"status": "ok", "retcode": 0, "data": {"user_id": int(self.account)}})
        return await super().handler(request)


async def issue(env):
    response = await env.client.post(CLAIMS, json={"account": QQ_USER})
    assert response.status_code == 200, response.text
    result = response.json()
    assert result["account"] == QQ_USER and result["receiver"] == CFG.self_id
    assert result["status"] == "waiting" and result["command"]
    return result["command"], f"{CLAIMS}/{result['id']}"


async def transmit(env, command, mid=750, **kw):
    body = _event_body(**({"message_id": mid, "message": command, "raw_message": command} | kw))
    return (await _post(env, body)).json()


@pytest.mark.parametrize("method", ["fresh", "group", "merged", "private"])
async def test_verify_private_after_group_does_not_move_history_or_replay(logged_in, method, caplog, monkeypatch):
    _simulate_send_intervals(monkeypatch)
    env = logged_in
    peer = Peer()
    _install(env, peer)
    async with session_scope() as db:
        await IdentityService(db).bind_account(
            subject_id=env.subject_id, connector_instance="onebot-old", external_account_id=QQ_USER, proof="proven",
        )
    if method == "private":
        early = await transmit(env, "私聊先到", 701)
        assert early["accepted"] and early["delivered"], early
    if method != "fresh":
        assert (await transmit(env, "一起去看灯", 702, message_type="group",
                               group_id=int(GROUP), sub_type="normal"))["accepted"]
        async with session_scope() as db:
            row = (await db.scalars(select(ActorAccount).where(ActorAccount.connector_instance == CFG.instance_id))).one()
            assert row.proof == "pending" and row.subject_id != env.subject_id
            aid, owner = row.id, row.subject_id
        if method == "merged":
            assert (await env.client.post("/v1/accounts/subjects/merge", json={
                "source_id": owner, "target_id": env.subject_id,
            })).status_code == 200
            assert (await env.client.post(f"/v1/accounts/{aid}/prove")).status_code == 404
    command, path = await issue(env)
    assert (await env.client.post(path + "/confirm")).status_code == 409
    assert (await transmit(env, command))["accepted"]
    assert (await transmit(env, command)).get("duplicate")
    observed = (await env.client.get(path)).json()
    assert observed["status"] == "received" and "command" not in observed
    identity = (await env.client.get("/v1/onebot/private-identity")).json()
    assert identity["endpoints"][0]["pending"] == observed and command not in str(identity)
    async with session_scope() as db:
        assert await IdentityService(db).resolve_account(CFG.instance_id, QQ_USER) is None
        assert not await db.scalar(select(Message.id).where(Message.text.contains(command)))
        assert not await db.scalar(select(Window.id).where(
            Window.channel == "onebot", Window.visibility == "subject_private", Window.subject_id == env.subject_id,
        ))
    confirmations = await asyncio.gather(*(env.client.post(path + "/confirm") for _ in range(2)))
    assert all(r.status_code == 200 for r in confirmations)
    assert confirmations[0].json() == confirmations[1].json()
    result = confirmations[0].json()
    assert result["status"] == "confirmed" and result["subject_id"] == env.subject_id
    assert command not in caplog.text
    if method == "private":
        assert (await transmit(env, "私聊先到", 701)).get("duplicate")
    assert (await transmit(env, "另一个人", 703, user_id=30004))["delivered"]
    accepted = await transmit(env, "今天继续", 704)
    assert accepted["accepted"] and accepted["delivered"], accepted
    async with session_scope() as db:
        assert await IdentityService(db).resolve_account(CFG.instance_id, QQ_USER) == env.subject_id
        assert await IdentityService(db).resolve_account("onebot-old", QQ_USER) == env.subject_id
        win = (await db.scalars(select(Window).where(
            Window.channel == "onebot", Window.visibility == "subject_private", Window.subject_id == env.subject_id,
        ))).one()
        if method == "private":
            previous = (await db.scalars(select(Window).where(Window.subject_id == owner))).one()
            assert previous.id != win.id and previous.historical_parent_id is None
            assert await db.scalar(select(Message.window_id).where(Message.text == "私聊先到")) == previous.id
        assert win.subject_id == env.subject_id and win.platform_account_ref == CFG.self_id
        texts = list(await db.scalars(select(Message.text).where(Message.window_id == win.id, Message.role == "user")))
        assert texts == ["今天继续"]
        if method != "fresh":
            assert aid == result["account_id"]
            assert (await db.get(Subject, owner)).merged_into == env.subject_id
            assert (await db.get(ActorAccount, aid)).subject_id == owner
            assert await db.scalar(select(Message.sender_subject_id).where(Message.text == "一起去看灯")) == owner
    assert any(row["action"] == "send_private_msg" and str(row["body"]["user_id"]) == QQ_USER for row in peer.sent)
    overview = (await env.client.get("/v1/onebot/private-identity")).json()
    mine = next(i for i in overview["accounts"] if i["id"] == result["account_id"])
    assert mine["window"] == win.id and mine["receiver"] == CFG.self_id
    impact = (await env.client.get(f"/v1/onebot/private-identity/{mine['id']}/impact")).json()
    assert impact["windows"] == 1 and impact["personal"] == impact["groups"] == 0
    response = await env.client.get(f"/v1/accounts/subjects/{env.subject_id}/details?section=accounts")
    detail = next(i for i in response.json()["items"] if i["account_id"] == result["account_id"])
    assert detail["instance"] == "default" and detail["receiver"] == CFG.self_id
    assert detail["subject_id"] == (env.subject_id if method == "fresh" else owner)
    assert "source_name" in detail and "private_route" not in detail
    bindings = (await env.client.get("/v1/accounts")).json()["accounts"]
    assert {row["connector_instance"] for row in bindings} == {"onebot-old", CFG.instance_id}
    url = f"/v1/accounts/{result['account_id']}"
    assert (await env.client.delete(url, headers={"If-Match": '"outdated"'})).status_code == 409
    async with session_scope() as db:
        assert (await db.get_one(ActorAccount, result["account_id"])).revoked_at is None
    assert (await env.client.delete(url, headers={"If-Match": f'"{impact["revision"]}"'})).status_code == 200
    assert (await transmit(env, "解绑之后", 705))["delivered"]
    async with session_scope() as db:
        assert not await IdentityService(db).resolve_account(CFG.instance_id, QQ_USER)
        after = await db.scalar(select(Window).join(Message, Message.window_id == Window.id).where(
            Message.role == "user", Message.text == "解绑之后",
        ))
        assert after and after.id != win.id and after.subject_id != env.subject_id
        assert not await IdentityService(db).owns_private_window(after, after.subject_id)


async def test_verification_command_is_private_and_does_not_enter_chat(logged_in, caplog):
    env = logged_in
    peer = Peer()
    _install(env, peer)
    command, path = await issue(env)
    for mid, change in enumerate([
        {"user_id": 33333}, {"message_type": "group", "group_id": int(GROUP)},
        {"user_id": int(CFG.self_id)}, {"sub_type": "group"},
        {"message": [{"type": "reply", "data": {"id": 22}}, {"type": "text", "data": {"text": command}}]},
        {"message": [{"type": "text", "data": {"text": command}}, {"type": "image", "data": {"file": "img"}}]},
        {"message": f"转述 {command}"},
    ], 811):
        await transmit(env, command, mid, **change)
        assert (await env.client.get(path)).json()["status"] == "waiting"
    async with session_scope() as db:
        for model in (ActorAccount, Message):
            assert await db.scalar(select(func.count()).select_from(model)) == 0
    assert not peer.sent and command not in caplog.text
    assert (await env.client.delete(path)).status_code == 200
    await transmit(env, command, 825)
    assert (await env.client.post(path + "/confirm")).status_code == 409


@pytest.mark.parametrize("state", ["wrong_bot", "expired", "recall", "new_command", "changed_config"])
async def test_confirm_rechecks_proof(logged_in, state):
    env = logged_in
    peer = Peer()
    connector = _install(env, peer)
    command, path = await issue(env)
    await transmit(env, command)
    assert (await env.client.get(path)).json()["status"] == "received"
    if state == "wrong_bot":
        peer.account = "12345"
    elif state == "expired":
        from ling.infra.models import QQAccountClaim

        async with session_scope() as db:
            (await db.get(QQAccountClaim, path.rsplit("/", 1)[1])).expires_at = utcnow() - timedelta(seconds=1)
    elif state == "recall":
        await _post(env, json.dumps({
            "post_type": "notice", "notice_type": "friend_recall", "message_id": 750,
            "user_id": int(QQ_USER), "self_id": int(CFG.self_id), "time": int(utcnow().timestamp()),
        }).encode())
    elif state == "changed_config":
        connector._ling_config_generation = 11
    else:
        await issue(env)
    assert (await env.client.post(path + "/confirm")).status_code == 409
    async with session_scope() as db:
        assert not await IdentityService(db).resolve_account(CFG.instance_id, QQ_USER)


@pytest.mark.parametrize("conflict", ["extra_account", "other_login", "group_during_verification", "private"])
async def test_mixed_holder_and_new_assignment_require_review(logged_in, conflict):
    env = logged_in
    _install(env, Peer())
    if conflict == "group_during_verification":
        command, path = await issue(env)
        await transmit(env, command)
    async with session_scope() as db:
        identity = IdentityService(db)
        if conflict == "other_login":
            holder = (await identity.create_user(username="holder", password="sample-login-password")).subject_id
            await identity.bind_account(subject_id=holder, connector_instance=CFG.instance_id,
                                        external_account_id=QQ_USER, proof="proven")
        else:
            holder = await identity.resolve_or_provision(CFG.instance_id, QQ_USER)
            if conflict == "extra_account":
                await identity.bind_account(subject_id=holder, connector_instance="other",
                                            external_account_id="987654")
            elif conflict == "private":
                db.add(Window(id="existing", subject_id=holder, actor_id="actor",
                              persona_id="persona", visibility="subject_private"))
    response = await (env.client.post(path + "/confirm") if conflict == "group_during_verification"
                      else env.client.post(CLAIMS, json={"account": QQ_USER}))
    assert response.status_code == 409 and holder not in response.text
    async with session_scope() as db:
        assert not (await db.get(Subject, holder)).merged_into
        assert await IdentityService(db).resolve_account(CFG.instance_id, QQ_USER) != env.subject_id


async def test_recheck_same_path_does_not_change_proof_split_uses_only_claim_period(logged_in):
    from ling.infra.models import MemoryRow

    env = logged_in
    _install(env, Peer())
    label = f"{CFG.instance_id}:{QQ_USER}"

    async def mark(key):
        async with session_scope() as db:
            db.add(MemoryRow(
                id=key, subject_id=env.subject_id, source_account=label, kind="assertion",
                text=key, origin="user_statement", source_event_ids=[f"message:{key}"],
                source_window_id="private", source_visibility="window_private", visibility="window_private",
            ))

    async with session_scope() as db:
        alias = await IdentityService(db).resolve_or_provision(CFG.instance_id, QQ_USER)
    await mark("before")
    for mid in (840, 841):
        command, path = await issue(env)
        assert (await transmit(env, command, mid))["accepted"]
        receipt = (await env.client.post(path + "/confirm")).json()
        async with session_scope() as db:
            row = await db.get(ActorAccount, receipt["account_id"])
            if mid == 840:
                stamp = row.updated_at
            else:
                assert row.updated_at == stamp
            for instance, receiver in (("other", CFG.self_id), ("default", "10009")):
                assert not await IdentityService(db).resolve_account(
                    CFG.instance_id, QQ_USER, private_path=(instance, receiver),
                )
    await mark("during")
    account = "/v1/accounts/" + receipt["account_id"]
    preview = f"/v1/accounts/subjects/{alias}/impact"
    active = (await env.client.get(preview)).json()
    assert active["revoked_paths"] == active["restored_memories"] == 1
    assert (await env.client.delete(account)).status_code == 200
    assert (await env.client.post(account + "/prove")).status_code == 409
    await mark("after")
    url = f"/v1/accounts/subjects/{alias}/unmerge"
    assert (await env.client.post(url, headers={"If-Match": f'"{active["revision"]}"'})).status_code == 409
    checked = (await env.client.get(preview)).json()
    assert checked["revoked_paths"] == 0 and checked["restored_memories"] == 1
    split = await env.client.post(url, headers={"If-Match": f'"{checked["revision"]}"'})
    assert split.status_code == 200 and split.json()["restored_memories"] == 1
    async with session_scope() as db:
        assert dict((await db.execute(select(MemoryRow.id, MemoryRow.subject_id))).all()) == {
            "before": env.subject_id, "during": alias, "after": env.subject_id,
        }
        assert not await IdentityService(db).resolve_account(CFG.instance_id, QQ_USER)
    command, path = await issue(env)
    assert (await transmit(env, command, 842))["accepted"]
    assert (await env.client.post(path + "/confirm")).json()["account_id"] == receipt["account_id"]


async def test_unsigned_event_needs_native_private_message_and_operator_login(logged_in, monkeypatch):
    from ling.kernel.inbound_intake import process_inbound_payload

    env = logged_in
    connector = _install(env, Peer())
    command, path = await issue(env)
    event = json.loads(_event_body(message=command, raw_message=command, message_id=900))
    native = event | {"sender": {"user_id": 22222}}

    async def get_message(method, payload):
        assert method == "get_msg" and str(payload["message_id"]) == "900"
        return native

    with monkeypatch.context() as patch:
        patch.setattr(connector, "_call", get_message)
        for ok in (False, True):
            if ok:
                native["sender"]["user_id"] = int(QQ_USER)
            received = await process_inbound_payload(
                env.app, connector, event, trusted_instance_key=("onebot", "default"),
            )
            assert received["accepted"] is ok
    assert (await env.client.get(path)).json()["status"] == "received"
    assert (await env.client.post(path + "/confirm")).status_code == 200


async def test_auto_registration_respects_pending_and_independent_accounts(logged_in):
    env = logged_in
    async with session_scope() as db:
        identity = IdentityService(db)
        await identity.bind_account(
            subject_id=env.subject_id, connector_instance=CFG.instance_id, external_account_id=QQ_USER, proof="pending",
        )
        assert await identity.resolve_or_provision(CFG.instance_id, QQ_USER, independent_only=True) is None
        other = await identity.resolve_or_provision(CFG.instance_id, "5723056", independent_only=True)
        assert other and other != env.subject_id
        assert await identity.resolve_or_provision(CFG.instance_id, "5723056", independent_only=True) == other
        (await db.get_one(Subject, other)).merged_into = env.subject_id
        await db.flush()
        assert await identity.resolve_or_provision(CFG.instance_id, "5723056", independent_only=True) is None
        assert await identity.resolve_or_provision(CFG.instance_id, "5723056") == other


async def test_revoke_when_counts_unavailable_requires_the_current_binding(logged_in, monkeypatch):
    from ling.api.routes import onebot_identity

    env = logged_in
    _install(env, Peer())
    command, path = await issue(env)
    assert (await transmit(env, command))["accepted"]
    response = await env.client.post(path + "/confirm")
    assert response.status_code == 200
    aid = response.json()["account_id"]

    async def tag():
        overview = (await env.client.get("/v1/onebot/private-identity")).json()
        row = next(a for a in overview["accounts"] if a["id"] == aid)
        assert row.get("binding_revision")
        return {"If-Match": f'"{row["binding_revision"]}"'}

    async def unavailable(*args, **kwargs):
        raise AssertionError("direct revocation must not wait for import counts")

    monkeypatch.setattr(onebot_identity, "removal_impact", unavailable)
    stale = await tag()
    async with session_scope() as db:
        binding = await db.get_one(ActorAccount, aid)
        binding.updated_at += timedelta(seconds=1)
    url = f"/v1/accounts/{aid}"
    assert (await env.client.delete(url, headers=stale)).status_code == 409
    async with session_scope() as db:
        assert (await db.get_one(ActorAccount, aid)).revoked_at is None
    fresh = await tag()
    assert fresh != stale
    assert (await env.client.delete(url, headers=fresh)).status_code == 200
    async with session_scope() as db:
        assert (await db.get_one(ActorAccount, aid)).revoked_at is not None
