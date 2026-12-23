"""Owner-only authored settings use the real HTTP surface and isolated PostgreSQL."""

import asyncio

import pytest
from httpx import ASGITransport, AsyncClient

from ling.domains.identity.service import IdentityService
from ling.infra.db import session_scope
from tests.integration.test_group_participation_acceptance import MENTION, PASS
from tests.integration.test_group_participation_acceptance import room as room  # noqa: F401
from tests.integration.test_group_participation_reflection import _configure
from tests.integration.test_natural_person_profile import path, update

pytestmark = pytest.mark.w0_web
BASE = "/v1/relationship/settings/"
GROUPS = "/v1/relationship/groups"


async def save(client, url, relationship="", impression="", *, revision=None):
    if revision is None:
        response = await client.get(url)
        assert response.status_code == 200, response.text
        revision = response.json()["revision"]
    return await client.put(url, json={
        "revision": revision, "relationship": relationship, "impression": impression,
    })


async def test_owner_controls_legacy_transition_and_revision(logged_in):
    env = logged_in
    client = env.client
    async with session_scope() as db:
        guest = await IdentityService(db).create_user(username="note-member", password="test-password-01")
    sid = guest.subject_id
    url = BASE + "person/" + sid
    initial = await client.get(url)
    assert initial.status_code == 200 and initial.headers["cache-control"] == "no-store"
    note = {"relationship": "旧交", "impression": "喜欢聊漫画", "affinity": 0}
    assert (await update(client, sid, actor_view=note)).status_code == 200
    assert (await save(client, url, "过时", revision=initial.json()["revision"])).status_code == 409
    old = (await client.get(url)).json()
    assert old["legacy"] == note and not old["relationship"]
    assert (await save(client, url)).json() == old
    async with AsyncClient(transport=ASGITransport(app=env.app), base_url=client.base_url,
                           headers={"Origin": str(client.base_url).rstrip("/")}) as member:
        assert (await member.post("/v1/auth/login", json={
            "username": "note-member", "password": "test-password-01",
        })).status_code == 200
        assert (await member.get(url)).status_code == (await member.get(GROUPS)).status_code == 403
        assert (await save(member, url, "不能改", revision=old["revision"])).status_code == 403
        response = await client.put(url, headers={"Origin": "https://outside.invalid"}, json={
            "revision": old["revision"], "relationship": "不能改", "impression": "",
        })
        assert response.status_code == 403
        replies = await asyncio.gather(*(save(client, url, name, revision=old["revision"])
                                         for name in ("同事", "同学")))
        assert sorted(r.status_code for r in replies) == [200, 409]
        current = (await client.get(url)).json()
        assert current["relationship"] in {"同事", "同学"} and current["legacy"] is None
        assert (await client.get(path(sid))).json()["actor_view"]["affinity"] is None
        assert (await update(client, sid, actor_view=note)).status_code == 409
        assert (await save(client, url, impression="善于倾听")).json()["relationship"] == ""
        cleared = (await save(client, url)).json()
        assert not any(cleared[k] for k in ("relationship", "impression", "legacy"))
        assert (await save(client, url, "回放", revision=current["revision"])).status_code == 409
        assert (await member.post("/v1/memory/forget")).status_code == 200
        assert (await save(client, url, "回放", revision=cleared["revision"])).status_code == 409


async def test_group_roster_is_independent_of_reflection(room):
    await _configure(room)
    await room.choose(83900, MENTION + "早", PASS)
    client = room.env.client
    group = (await client.get(GROUPS)).json()["items"][0]
    url = BASE + "group/" + group["id"]
    assert group["instance"] == "default" and group["channel"] == "onebot"
    assert (await save(client, url, "画室")).json()["relationship"] == "画室"
    assert (await client.get(BASE + "person/" + group["id"])).status_code == 404
    assert (await client.get(BASE + "group/" + room.env.subject_id)).status_code == 404
    assert (await save(client, url, "过长" * 150)).status_code == 422
    assert (await client.get(url)).json()["relationship"] == "画室"
