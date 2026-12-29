"""A logical group and its time line never become an authorization to see another window."""

from __future__ import annotations

import asyncio
from datetime import timedelta
from types import SimpleNamespace

import pytest
from sqlalchemy import func, select

from ling.domains.conversation.service import ConversationService
from ling.domains.memory.astrbot_import import _ensure_group_window
from ling.infra.db import session_scope
from ling.infra.group_identity import current_group
from ling.infra.models import (
    ConnectorInstance,
    GroupIdentity,
    GroupSource,
    Message,
    Subject,
    Window,
    utcnow,
)
from ling.infra.platform_window import resolve_platform_window
from tests.integration.test_platform_window_identity import _common, _install_slots, _route

pytestmark = pytest.mark.w0_web


async def _pair(env):
    await _install_slots()
    a, b = await asyncio.gather(
        _route(env, account="100001"),
        _route(env, account="100002", namespaces=("second", "other")),
    )
    assert a[0] != b[0]
    async with session_scope() as db:
        group = await current_group(db, a[0])
        assert group and group == await current_group(db, b[0])
        return group.id, a[0], b[0]


async def _add(env, window, text, at, *, reply=None):
    async with session_scope() as db:
        view = await ConversationService(db, actor_id=env.settings.actor_id).add_message(
            window, role="user", text=text, attention_state="unseen", reply_to_message_id=reply,
        )
        message = await db.get_one(Message, view.message_id)
        message.platform_event_at = at
        message.platform_received_at = utcnow()
        return message.id


async def test_concurrent_native_and_imported_groups_use_only_trusted_ids(logged_in):
    env = logged_in
    await _install_slots()

    async def imported():
        async with session_scope() as db:
            return await _ensure_group_window(db, target=SimpleNamespace(
                actor_id=env.settings.actor_id, persona_id="elsewhere", instance_id="imported",
                destination=SimpleNamespace(subject_id=env.subject_id, bot_qq="100003"),
            ), record=SimpleNamespace(group_id="97888"))

    archive, (first, _), (second, _) = await asyncio.gather(
        imported(), _route(env, account="100001"),
        _route(env, account="100002", namespaces=("second", "other")),
    )
    async with session_scope() as db:
        assert await db.scalar(select(func.count()).select_from(GroupIdentity)) == 1
        assert set(await db.scalars(select(GroupSource.window_id))) == {first, second, archive}
        assert await db.scalar(select(GroupSource.evidence).where(GroupSource.window_id == archive)) == "import"
        assert not (await db.get_one(Window, archive)).trusted_instance_key
        original = await current_group(db, first)
        assert original.external_id == "97888" and original.namespace == "qq"
        for instance in ("one", "two"):
            db.add(ConnectorInstance(scope="qqbot", instance_id=instance, display_name="接入-" + instance, enabled=True))
        await db.flush()
        for instance, app_id in (("one", "100001"), ("two", "100002")):
            w, _ = await resolve_platform_window(
                db, **_common(env), channel="qqbot", account=app_id, reference=f"{instance}:group:97888",
                instance_key=("qqbot", instance),
            )
            w.display_name_override = "同名群"
            assert (await current_group(db, w.id)).namespace == "qqbot:" + app_id
        w, _ = await resolve_platform_window(
            db, **(_common(env) | {"actor_id": "another"}), channel="onebot", account="100004",
            reference="four:group:97888", instance_key=("onebot", "other"),
        )
        assert (await current_group(db, w.id)).id != original.id
        unknown, _ = await resolve_platform_window(
            db, **_common(env), channel="onebot", account="100004",
            reference="four:group:anonymous", instance_key=("onebot", "other"),
        )
        assert not await current_group(db, unknown.id)
        assert await db.scalar(select(func.count()).select_from(GroupIdentity)) == 4


async def test_directory_and_pages_filter_sources_before_count_search_and_quote(logged_in):
    env = logged_in
    gid, a, b = await _pair(env)
    now = utcnow()
    m1 = await _add(env, a, "雨里的纸船", now - timedelta(minutes=3))
    m2 = await _add(env, b, "再放一只纸船", now - timedelta(minutes=2))
    m3 = await _add(env, a, "后来呢", now - timedelta(minutes=1), reply=m1)
    m4 = await _add(env, b, "另一端的新消息", now)
    url = "/v1/groups/" + gid
    listing = await env.client.get("/v1/sessions")
    assert listing.status_code == 200, listing.text
    pair = [s for s in listing.json()["sessions"] if s.get("group_id") == gid]
    assert len(pair) == 1 and pair[0]["group_source_count"] == 2
    assert pair[0]["message_count"] == pair[0]["unread_count"] == 4
    assert pair[0]["last_message_preview"] == "另一端的新消息"
    detail = (await env.client.get(url)).json()
    assert len(detail["sources"]) == 2 and detail["primary"] == a
    response = await env.client.get(url + "/messages?limit=2")
    assert response.status_code == 200, response.text
    page = response.json()
    assert [m["message_id"] for m in page["messages"]] == [m3, m4]
    second = (await env.client.get(url + "/messages", params={"limit": 2, "before": page["next_before"]})).json()
    assert [m["message_id"] for m in second["messages"]] == [m1, m2] and not second["next_before"]
    same = (await env.client.get(url + "/messages?search=纸船")).json()
    assert [m["window_id"] for m in same["messages"]] == [a, b]
    source = next(s for s in detail["sources"] if s["window_id"] == a)
    change = {"revision": detail["revision"], "start": 1, "end": 1, "excluded": True}
    amend = url + "/sources/" + source["id"]
    assert (await env.client.put(amend, json=change)).status_code == 200
    stale = await env.client.get(url + "/messages", params={"before": page["next_before"]})
    assert stale.status_code == 404, stale.text
    raw = (await env.client.get(f"/v1/sessions/{b}")).json()
    assert raw["session_id"] == b and raw["group_id"] == gid
    after = (await env.client.get(url + "/messages")).json()
    assert [m["message_id"] for m in after["messages"]] == [m2, m3, m4]
    assert "雨里的纸船" not in str(after) and m1 not in str(after)
    # A direct original link stays usable even when excluded from the combined time line.
    original = (await env.client.get(f"/v1/sessions/{a}/messages")).json()
    assert [m["message_id"] for m in original["messages"]] == [m1, m3]
    latest = (await env.client.get(url)).json()
    changed = next(s for s in latest["sources"] if s["excluded"])
    assert (await env.client.put(url + "/sources/" + changed["id"], json={
        "revision": latest["revision"], "excluded": False,
    })).status_code == 200
    async with session_scope() as db:
        db.add(Subject(id="other-owner"))
        await db.flush()
        hidden = await db.get_one(Window, b)
        hidden.subject_id = "other-owner"
        hidden.display_name_override = "不可见的名字"
    listing = await env.client.get("/v1/sessions?limit=1&search=另一端")
    assert listing.json()["sessions"] == []
    assert (await env.client.get(url + "/messages?search=另一端")).json()["messages"] == []
    assert (await env.client.get(url + "/messages", params={"before": m4})).status_code == 404
    visible = (await env.client.get("/v1/sessions")).json()
    assert len([s for s in visible["sessions"] if s.get("group_id") == gid]) == 1
    assert "不可见的名字" not in str(visible) and m4 not in str(visible)
    shown = next(s for s in visible["sessions"] if s.get("group_id") == gid)
    assert shown["unread_count"] == shown["message_count"] == 2 and shown["group_source_count"] == 1
    assert (await env.client.get(f"/v1/sessions/{b}")).status_code == 404


async def test_ordinary_route_is_versioned_and_disabled_accounts_never_become_primary(logged_in):
    env = logged_in
    gid, a, b = await _pair(env)
    url = "/v1/groups/" + gid
    first = (await env.client.get(url)).json()
    body = {"primary": b, "revision": first["revision"], "paused": False}
    reply = await env.client.put(url + "/participation", json=body)
    assert reply.status_code == 200 and reply.json()["primary"] == b
    assert (await env.client.put(url + "/participation", json={**body, "primary": a})).status_code == 409
    async with session_scope() as db:
        (await db.get_one(ConnectorInstance, ("onebot", "other"))).enabled = False
    second = (await env.client.get(url)).json()
    assert second["primary"] == a
    assert (await env.client.put(url + "/participation", json={**body, "revision": second["revision"]})).status_code == 409
