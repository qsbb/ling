import asyncio
from datetime import timedelta

import pytest
from sqlalchemy import select

from ling.infra.db import session_scope
from ling.infra.models import utcnow
from ling.universal import service as s
from ling.universal.protocol import Catalog, Grant, Receipt
from tests.regression.chat_fixture import new_window

pytestmark = pytest.mark.w0_web

MOTION = {
    "id": "motion",
    "kind": "action",
    "inputSchema": {"properties": {"name": {"enum": ["点头", "微笑"]}}, "required": ["name"]},
    "supports": ["status", "cancel"],
}
CAT = {
    "type": "catalog.result",
    "resource": "cat",
    "revision": "r1",
    "capabilities": [MOTION, {"id": "speech", "kind": "speech"}],
}


async def provision(env):
    window = await new_window(env)
    async with session_scope() as db:
        ep = s.Endpoint(
            id=s.uid(),
            actor_id=env.settings.actor_id,
            name="形象",
            enabled=True,
            device="device",
            token="",
            ips="",
            url="",
            transport="poll",
        )
        db.add(ep)
        await db.flush()
        await s.handshake(db, ep, ep.device)
        await s.publish(db, ep, Catalog(**CAT))
        for cid in ["motion", "speech"]:
            await s.grant(
                db, ep, Grant(source=window, capability=cid, revision="r1", policy="allow")
            )
        return ep.id, window


async def issue(env, key, tid, *, name="motion", anchor=None):
    async with session_scope() as db:
        ep = await s.endpoint(db, env.settings.actor_id, key)
        rule = await db.scalar(
            select(s.Rule).where(s.Rule.endpoint == key, s.Rule.capability == name)
        )
        args = {"name": "点头"} if name == "motion" else {"text": "地址只发到手机"}
        return (
            await s.enqueue(
                db,
                env.settings,
                ep,
                rule,
                args,
                tid=tid,
                attempt=0,
                choice=1,
                snapshot=s.capture(ep, rule),
                gate=s.permit(env.settings, rule.source),
                anchor=anchor,
            )
        ).id


async def take(env, key):
    async with session_scope() as db:
        ep = await s.endpoint(db, env.settings.actor_id, key)
        return await s.claim(db, env.settings, ep)


async def report(env, key, oid, state="completed", seq=1, gen=1, original=None):
    async with session_scope() as db:
        ep = await s.endpoint(db, env.settings.actor_id, key)
        return await s.receipt(
            db,
            env.settings,
            ep,
            Receipt(
                type="receipt",
                operation_id=oid,
                generation=gen,
                original_generation=original,
                sequence=seq,
                state=state,
            ),
        )


async def test_one_claim_recovery_no_resend(logged_in):
    env = logged_in
    key, _ = await provision(env)
    oid = await issue(env, key, "t1")
    assert oid == await issue(env, key, "t1")
    claimed = await asyncio.gather(take(env, key), take(env, key))
    assert claimed.count(None) == 1
    assert next(x for x in claimed if x)["operation_id"] == oid
    assert (await report(env, key, oid, "accepted"))["state"] == "accepted"
    async with session_scope() as db:
        ep = await s.endpoint(db, env.settings.actor_id, key)
        await s.handshake(db, ep, ep.device)
        await s.publish(db, ep, Catalog(**CAT))
    with pytest.raises(s.Rejected):
        await report(env, key, oid, seq=2)
    assert (await take(env, key))["type"] == "status"
    assert await take(env, key) is None
    assert (await report(env, key, oid, seq=2, gen=2, original=1))["applied"]
    assert await take(env, key) is None


async def test_versions_and_independent_grants(logged_in):
    env = logged_in
    key, win = await provision(env)
    old = await issue(env, key, "t1")
    keep = await issue(env, key, "t1", name="speech")
    async with session_scope() as db:
        ep = await s.endpoint(db, env.settings.actor_id, key)
        for i, policy in enumerate(["off", "allow"], 1):
            await s.grant(
                db,
                ep,
                Grant(source=win, capability="motion", policy=policy, revision="r1", version=i),
            )
    assert (await take(env, key))["operation_id"] == keep
    assert await take(env, key) is None
    async with session_scope() as db:
        assert (await db.get(s.Call, old)).state == "cancelled"
    await issue(env, key, "t2")
    async with session_scope() as db:
        ep = await s.endpoint(db, env.settings.actor_id, key)
        await s.publish(db, ep, Catalog(**{**CAT, "resource": "other"}))
    assert await take(env, key) is None
    with pytest.raises(s.Rejected):
        await issue(env, key, "t3")


async def test_anchor_expiry_and_receipt_order(logged_in):
    env = logged_in
    key, _ = await provision(env)
    sound = await issue(env, key, "t1", name="speech")
    nod = await issue(env, key, "t1", anchor=sound)
    assert (await take(env, key))["operation_id"] == sound
    assert await take(env, key) is None
    await report(env, key, sound, "started", 2)
    assert not (await report(env, key, sound, "accepted", 1))["applied"]
    call = await take(env, key)
    assert call["operation_id"] == nod and "地址" not in str(call)
    await report(env, key, nod)
    assert not (await report(env, key, nod, "failed", 2))["applied"]
    past = await issue(env, key, "t2")
    async with session_scope() as db:
        (await db.get(s.Call, past)).expires = utcnow() - timedelta(seconds=1)
    assert await take(env, key) is None
