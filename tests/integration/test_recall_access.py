"""A simulation is specific to a route. Its counts do not confirm actual transmission."""

from __future__ import annotations

import pytest
from sqlalchemy import select, update

from ling.domains.awareness.service import AwarenessService, IsolationMode
from ling.domains.identity.service import IdentityService
from ling.infra.db import session_scope
from ling.infra.models import (
    GroupSource,
    MemoryRow,
    Message,
    ModelCallEvidence,
    PromptSnapshot,
    Window,
    utcnow,
)
from tests.integration.test_group_directory import _pair
from tests.integration.test_group_routing import _bot, _in
from tests.integration.test_platform_group_proof import authority
from tests.integration.test_private_continuity import ROUTES, _preview, _scope
from tests.integration.test_prompt_snapshot import (
    _CapturingProvider,
    _get_prompt,
    _new_window,
    _reply,
    _run_turn,
)

pytestmark = pytest.mark.w0_web
URL = "/v1/memory/recall-debug"


async def _choices(env, a, b, prop):
    async with session_scope() as db:
        await db.execute(update(Window).where(Window.id.in_((a, b))).values(title="同一扇窗"))
    response = await env.client.get(URL + "/windows")
    assert response.status_code == 200, response.text
    assert "no-store" in response.headers["cache-control"]
    targets = {row["id"]: row for row in response.json()[prop]}
    assert targets[a]["title"] == targets[b]["title"]
    assert targets[a]["receiver"] != targets[b]["receiver"]
    assert targets[a]["instance"] != targets[b]["instance"]


async def _ask(env, wid, scope="private", status=200):
    response = await env.client.post(URL, json=dict(
        query="我的古典吉他课在哪一天？" if scope == "private" else "星桥图书馆",
        scope=scope, window_id=wid,
    ))
    assert response.status_code == status, response.text
    if status == 200:
        assert "no-store" in response.headers["cache-control"]
    return response.json()


async def test_eligibility_is_counted_without_leaking_unshared_imports(logged_in):
    env = logged_in
    original, source, target = await _scope(env)
    await _choices(env, source, target, "windows")
    await _ask(env, target, "group", 404)
    blocked = await _ask(env, target)
    assert blocked["access"]["imports"] == dict(total=2, proof_missing=0, not_shared=2, in_scope=0, statements=0)
    assert "周四晚上" not in str(blocked) and "街景" not in str(blocked)
    assert (await env.client.put(ROUTES, json=await _preview(env, source, target))).status_code == 200
    enabled = await _ask(env, target)
    assert enabled["access"]["imports"] == dict(total=2, proof_missing=0, not_shared=0, in_scope=2, statements=1)
    assert "周四晚上" in enabled["rendered_evidence"]
    async with session_scope() as db:
        await IdentityService(db).revoke_account(original)
    expired = await _ask(env, target)
    assert expired["access"]["imports"] == dict(total=2, proof_missing=2, not_shared=0, in_scope=0, statements=0)
    assert "周四晚上" not in str(expired) and "街景" not in str(expired)


async def test_group_simulation_checks_target_and_old_origin(logged_in, monkeypatch):
    env = logged_in
    _, a, b = await _pair(env)
    first, _ = _bot(False)
    second, _ = _bot(True)
    first._ling_instance_key, second._ling_instance_key = ("onebot", "default"), ("onebot", "other")
    await _in(env, first, 801, "周六在星桥图书馆见面")
    async with session_scope() as db:
        await AwarenessService(db).set_mode(env.subject_id, IsolationMode.continuous)
        mid = await db.scalar(select(Message.id).where(Message.window_id == a, Message.role == "user"))
        assert mid
        db.add(MemoryRow(id="group-subject", subject_id=env.subject_id, kind="assertion", text="周六在星桥图书馆见面",
                         source_message_id=mid, source_event_ids=["message:" + mid], visibility="group_scope",
                         source_visibility="group_scope", origin="verified_source", source_window_id=a))
    await _choices(env, a, b, "groups")
    await _ask(env, b, "private", 404)
    await _ask(env, "absent", "group", 404)

    def connector(app, channel, instance):
        assert channel == "onebot" and instance == "other"
        return second

    monkeypatch.setattr("ling.capabilities.channels.connector_for_instance", connector)
    denied = await _ask(env, b, "group")
    assert denied["access"]["history"] == "unavailable"
    assert "周六" not in str(denied)

    def edit(data):
        data["visible_originals"] = [dict(group="97888", instance="default", account="100001", message_id="801")]

    async with authority(monkeypatch, edit):
        allowed = await _ask(env, b, "group")
        assert allowed["access"] == dict(state="group", history="verified", originals=1, other_routes=1,
                                         other_originals=1)
        assert "周六" in allowed["rendered_evidence"]
        async with session_scope() as db:
            await db.execute(update(GroupSource).where(GroupSource.window_id == b).values(excluded=True))
        await _ask(env, b, "group", 404)
        assert b not in {row["id"] for row in (await env.client.get(URL + "/windows")).json()["groups"]}


async def test_prompt_distinguishes_compilation_and_recorded_attempts(logged_in):
    env = logged_in
    turn, events = await _run_turn(
        env, window_id=await _new_window(env.client), text="去哪里玩呢", provider=_CapturingProvider(),
    )
    mid, _ = _reply(events)
    async with session_scope() as db:
        snap = await db.scalar(select(PromptSnapshot).where(PromptSnapshot.turn_id == turn))
        snap.payload = {**snap.payload, "context": {"evidence_selected": 2, "evidence_dropped": 3}}
        attempt = (await db.get_one(Message, mid)).attempt
        rows = list(await db.scalars(select(ModelCallEvidence).where(
            ModelCallEvidence.reference == turn, ModelCallEvidence.attempt == attempt,
        )))
        for row in rows:
            row.data = {}
        db.add(ModelCallEvidence(id="transport", kind="reply", reference=turn, sources=[], attempt=attempt,
                                 data={}, created_at=utcnow()))
    for values, expected in (
        ([False], "均未带入"), ([False, None], "缺少记忆线索"), ([False, True], "至少一次有响应"),
    ):
        async with session_scope() as db:
            (await db.get_one(ModelCallEvidence, "transport")).data = {"attempts": [
                {"called": True, "result": "returned"} | ({"evidence_included": v} if v is not None else {})
                for v in values
            ]}
        note = (await _get_prompt(env.client, mid))["note"]
        assert "命中 5 条，编入本轮提示 2 条" in note and expected in note
