"""Prove opt-in at ordinary Web generation, with real Postgres and no external models."""

from datetime import UTC, datetime, timedelta

import pytest
from httpx import ASGITransport, AsyncClient
from sqlalchemy import select

from ling.domains.awareness.service import AwarenessService, IsolationMode
from ling.domains.identity.service import IdentityService
from ling.infra.db import session_scope
from ling.infra.models import Message, OutboxEvent, Window
from ling.infra.worldbook_scope import WorldbookChatGrant
from ling.models.router import StreamOutcome
from ling.ports.model import ModelChunk
from tests.integration.test_chat_disclosure import _set
from tests.integration.test_memory_pipeline import _send
from tests.integration.test_worldbook_live_entrypoints import (
    HIDDEN,
    KEY,
    KNOWN,
    PLOT,
    RAW,
    RIVAL,
    _activate,
    _archive,
    _model,
)

pytestmark = pytest.mark.w0_web
TRIGGER = f"你还记得{KEY}吗？"
ECHO = f"我记得是：{KNOWN}。"


async def _new_window(client, persona_id=None):
    res = await client.post("/v1/sessions", json={"title": "世界书隔离验证"})
    assert res.status_code == 201, res.text
    sid = res.json()["session_id"]
    if persona_id:
        change = {"set": {"persona_id": persona_id}}
        preview = await client.post(f"/v1/sessions/{sid}/dialogue-policy/preview", json=change)
        assert preview.status_code == 200, preview.text
        confirmed = await client.put(f"/v1/sessions/{sid}/dialogue-policy", json={
            **change, "preview_token": preview.json()["preview_token"],
        })
        assert confirmed.status_code == 200, confirmed.text
    return sid


def _path(sid):
    return f"/v1/sessions/{sid}/worldbook"


def _grant_data(view):
    claim = view["items"][0]
    return {
        "batch_id": claim["batch_id"], "claim_id": claim["claim_id"],
        "source_revision": claim["source_revision"], "expected_revision": claim["revision"],
        "model_ref": view["target"]["model_ref"], "enabled": True,
        "expires_at": (datetime.now(UTC) + timedelta(minutes=30)).isoformat(),
    }


async def _wrap_reply(env, monkeypatch, participant_callback=None):
    router = env.app.state.router
    original = router.stream
    seen = []

    async def generate(config, *, profile, messages, **kwargs):
        plain = "\n".join(m.content for m in messages)
        if "本窗口按关键词获准参考的虚构世界书" in plain:
            assert kwargs.get("allow_fallback") is False and not kwargs.get("tools")
            seen.append(plain)
            yield ModelChunk(delta=ECHO), StreamOutcome(text=ECHO, delivered_any=True)
            if participant_callback is not None:
                await participant_callback()
            yield ModelChunk(done=True), StreamOutcome(text=ECHO, delivered_any=True)
            return
        seen.append(plain)
        async for item in original(config, profile=profile, messages=messages, **kwargs):
            yield item

    monkeypatch.setattr(router, "stream", generate)
    return seen


async def test_explicit_worldbook_ordinary_web_egress_and_no_echo_recall(logged_in, monkeypatch):
    env, client = logged_in, logged_in.client
    await _model(env, monkeypatch)
    a, b = await _archive(client), await _archive(client, RIVAL)
    await _activate(client, a)
    sid = await _new_window(client, a["persona_id"])
    sibling = await _new_window(client, a["persona_id"])
    rival = await _new_window(client, b["persona_id"])
    control = await client.get(_path(sid))
    assert control.status_code == 200, control.text
    assert control.headers["cache-control"] == "no-store"
    view = control.json()
    assert len(view["items"]) == 1, view
    assert view["items"][0]["text"] == KNOWN
    assert all(deny not in control.text for deny in (HIDDEN, PLOT, RAW, RIVAL))
    _want = _grant_data(view)
    assert (await client.put(_path(rival), json=_want)).status_code == 409
    assert (await client.put(_path(sid), json={**_want, "claim_id": a["draft"]["claims"][1]["id"]})).status_code == 409
    assert (await client.put(_path(sid), json={**_want, "claim_id": a["draft"]["claims"][2]["id"]})).status_code == 409
    assert (await client.put(_path(sid), json={**_want, "source_revision": 99})).status_code == 409
    assert (await client.put(_path(sid), json={**_want, "model_ref": "0"*64})).status_code == 409
    assert (await client.put(_path(sid), json=_want, headers={"Origin": "https://elsewhere.invalid"})).status_code == 403

    # The legacy isolated grant for the other matching persona window is not ordinary-chat authority.
    # That API resolves stored rather than runtime pin, so explicitly set a valid stored match here.
    async with session_scope() as s:
        (await s.get(Window, sibling)).persona_id = a["persona_id"]
    isolated = await _set(env, sibling, f"role-inheritance:{a['id']}:{_want['claim_id']}", a["revision"], "detail")
    assert isolated.status_code == 200, isolated.text

    seen = await _wrap_reply(env, monkeypatch)
    await _send(client, sid, TRIGGER)
    await _send(client, sibling, TRIGGER)
    assert seen and KNOWN not in "\n".join(seen)  # no implicit transfer across APIs or windows
    seen.clear()
    change = await client.put(_path(sid), json=_want)
    assert change.status_code == 200, change.text
    await _send(client, sid, "晚饭吃点什么？")
    assert seen and KNOWN not in "\n".join(seen)
    seen.clear()
    events = await _send(client, sid, TRIGGER)
    assert KNOWN in "\n".join(seen) and all(no not in "\n".join(seen) for no in (RAW, HIDDEN, PLOT, RIVAL))
    assert ECHO in str(events) and all(event[0] != "delta" for event in events)
    async with session_scope() as s:
        reply = await s.scalar(select(Message).where(Message.window_id == sid, Message.text == ECHO))
        assert reply and reply.memory_hidden_at is not None
        jobs = list(await s.scalars(select(OutboxEvent).where(
            OutboxEvent.payload["turn_id"].as_string() == reply.turn_id,
        )))
        assert not jobs
    display = (await client.get(f"/v1/sessions/{sid}/messages")).json()
    assert ECHO in str(display)
    revoke = await client.put(_path(sid), json={
        "batch_id": _want["batch_id"], "claim_id": _want["claim_id"],
        "expected_revision": change.json()["revision"], "enabled": False,
    })
    assert revoke.status_code == 200, revoke.text
    seen.clear()
    await _send(client, sid, TRIGGER)
    await _send(client, sibling, TRIGGER)
    assert seen and KNOWN not in "\n".join(seen)
    assert ECHO in str((await client.get(f"/v1/sessions/{sid}/messages")).json())


async def test_revocation_during_generation_withholds_output_and_other_logins_closed(logged_in, monkeypatch):
    env, client = logged_in, logged_in.client
    await _model(env, monkeypatch)
    a = await _archive(client)
    await _activate(client, a)
    sid = await _new_window(client, a["persona_id"])
    view = (await client.get(_path(sid))).json()
    body = _grant_data(view)
    grant = await client.put(_path(sid), json=body)
    assert grant.status_code == 200, grant.text
    async with session_scope() as s:
        await IdentityService(s).create_user(username="worldbook-outsider", password="test-only-password")
    async with AsyncClient(transport=ASGITransport(app=env.app), base_url=client.base_url,
                           headers={"Origin": str(client.base_url).rstrip("/")}) as visitor:
        login = await visitor.post("/v1/auth/login", json={
            "username": "worldbook-outsider", "password": "test-only-password",
        })
        assert login.status_code == 200
        assert (await visitor.get(_path(sid))).status_code == 403
        assert (await visitor.put(_path(sid), json=body)).status_code == 403

    revoked = []

    async def revoke():
        done = await client.put(_path(sid), json={
            "batch_id": body["batch_id"], "claim_id": body["claim_id"], "enabled": False,
            "expected_revision": grant.json()["revision"],
        })
        assert done.status_code == 200, done.text
        revoked.append(True)

    seen = await _wrap_reply(env, monkeypatch, revoke)
    events = await _send(client, sid, TRIGGER)
    assert revoked and KNOWN in "\n".join(seen) and ECHO not in str(events)
    assert ECHO not in str((await client.get(f"/v1/sessions/{sid}/messages")).json())


@pytest.mark.parametrize("change", ["expired", "sealed", "withdrawn", "forgotten", "window_policy"])
async def test_worldbook_next_turn_rechecks_each_boundary(logged_in, monkeypatch, change):
    env, client = logged_in, logged_in.client
    await _model(env, monkeypatch)
    a = await _archive(client)
    await _activate(client, a)
    sid = await _new_window(client, a["persona_id"])
    data = _grant_data((await client.get(_path(sid))).json())
    grant = await client.put(_path(sid), json=data)
    assert grant.status_code == 200, grant.text
    if change == "expired":
        async with session_scope() as s:
            row = await s.get(WorldbookChatGrant, (sid, data["batch_id"], data["claim_id"]))
            row.expires_at = datetime.now(UTC) - timedelta(seconds=1)
    elif change == "sealed":
        async with session_scope() as s:
            await AwarenessService(s).set_mode(env.subject_id, IsolationMode.sealed)
    elif change == "withdrawn":
        response = await client.post(f"/v1/role-inheritance/{a['id']}/withdraw-shelf", json={
            "revision": a["revision"], "shelf": "worldbook",
        })
        assert response.status_code == 200, response.text
    elif change == "forgotten":
        assert (await client.post("/v1/memory/forget")).status_code == 200
    else:
        change_body = {"set": {"group_turn_budget": 2}}
        preview = await client.post(f"/v1/sessions/{sid}/dialogue-policy/preview", json=change_body)
        change_response = await client.put(f"/v1/sessions/{sid}/dialogue-policy", json={
            **change_body, "preview_token": preview.json()["preview_token"],
        })
        assert change_response.status_code == 200, change_response.text
    seen = await _wrap_reply(env, monkeypatch)
    await _send(client, sid, TRIGGER)
    assert seen and KNOWN not in "\n".join(seen)
