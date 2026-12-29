"""Cross-account group authoring uses a reviewed, persona-specific choice per field."""

import asyncio

import pytest
from httpx import ASGITransport, AsyncClient

from ling.domains.identity.service import IdentityService
from ling.infra.db import session_scope
from ling.infra.models import Window, WindowDialogueOverride
from ling.kernel.inbound_intake import group_style_note
from ling.kernel.pending_reply import projections_current
from ling.kernel.relationship_setting import background
from tests.integration.test_group_directory import _pair
from tests.integration.test_relationship_settings import BASE, GROUPS, save

pytestmark = pytest.mark.w0_web


async def _read(env, wid):
    async with session_scope() as db:
        w = await db.get_one(Window, wid)
        return (await background(
            db, actor_id=env.settings.actor_id, window_id=wid, subject_id=None, group=True,
        ), *await group_style_note(db, w))


async def test_choose_origins_per_field_without_replacing_individuals(logged_in):
    env = logged_in
    client = env.client
    group, a, b = await _pair(env)
    url = f"/v1/groups/{group}/context/{b}"
    listing = (await client.get(GROUPS)).json()["items"]
    assert {g["receiver"] for g in listing if g["group_id"] == group} == {"100001", "100002"}
    assert (await save(client, BASE + "group/" + a, "棋友", "安静")).status_code == 200
    assert (await save(client, BASE + "group/" + b, "同学", "热闹")).status_code == 200
    assert (await client.put(f"/v1/group-culture/windows/{a}/advice", json={
        "instance_id": "default", "revision": None, "text": "周末下棋",
    })).status_code == 200
    draft = await client.get(url)
    assert draft.status_code == 200, draft.text
    current = draft.json()
    assert {r["relationship"] for r in current["accounts"]} == {"棋友", "同学"}
    assert not any(current["shared"].values())
    start, note, _ = await _read(env, b)
    assert start.relationship == "同学" and "周末下棋" not in note
    data = dict(revision=current["revision"], relationship="棋友", impression=None, advice="周末下棋")
    result = await client.put(url, json=data)
    assert result.status_code == 200, result.text
    after, note, ref = await _read(env, b)
    assert (after.relationship, after.impression) == ("棋友", "热闹") and after.source != start.source
    assert "周末下棋" in note and ref
    assert (await _read(env, a))[0].impression == "安静"
    assert (await client.put(url, json=data)).status_code == 409
    clear = dict(revision=result.json()["revision"], relationship="", impression="", advice="")
    cleared = (await client.put(url, json=clear)).json()
    assert (await _read(env, a)) == (None, "", None)
    assert (await _read(env, b)) == (None, "", None)
    async with session_scope() as db:
        assert not await projections_current(db, sources={ref}, window_id=b, subject_id=env.subject_id)
    assert (await client.put(url, json={**current["shared"], "revision": cleared["revision"]})).status_code == 200
    assert (await _read(env, b))[0].relationship == "同学"
    assert "周末下棋" in (await _read(env, a))[1]


async def test_local_change_competing_edit_and_persona_switch_require_fresh_choice(logged_in):
    env = logged_in
    client = env.client
    group, a, b = await _pair(env)
    url = f"/v1/groups/{group}/context/"
    current = (await client.get(url + a)).json()
    data = dict(revision=current["revision"], relationship="朋友", impression=None, advice="晚来")
    assert (await save(client, BASE + "group/" + b, "另一个背景")).status_code == 200
    assert (await client.put(url + a, json=data)).status_code == 409
    data["revision"] = (await client.get(url + b)).json()["revision"]
    edits = await asyncio.gather(*(client.put(url + wid, json={**data, "advice": wid}) for wid in (a, b)))
    assert sorted(r.status_code for r in edits) == [200, 409]
    assert (await _read(env, b))[0].relationship == "朋友"
    async with session_scope() as db:
        db.add(WindowDialogueOverride(window_id=b, updated_by="editor", overrides={"persona_id": "other"}))
    info = (await client.get(url + b)).json()
    assert [r["window"] for r in info["accounts"]] == [b] and info["persona"] == "other"
    assert (await _read(env, b))[0].relationship == "另一个背景"
    assert (await _read(env, a))[0].relationship == "朋友"
    assert (await client.get(url + "unknown")).status_code == 404
    async with session_scope() as db:
        await IdentityService(db).create_user(username="group-reader", password="test-password-02")
    async with AsyncClient(transport=ASGITransport(app=env.app), base_url=client.base_url,
                           headers={"Origin": str(client.base_url).rstrip("/")}) as member:
        assert (await member.post("/v1/auth/login", json={
            "username": "group-reader", "password": "test-password-02",
        })).status_code == 200
        assert (await member.get(url + b)).status_code == 403
        assert (await member.put(url + b, json=data)).status_code == 403
