"""Synthetic OneBot events, real identity, memory outbox, snapshots and PostgreSQL.

Only the external chat model and platform delivery are substituted; no NAS or real QQ account.
"""

from __future__ import annotations

import json
from datetime import timedelta

import pytest
from sqlalchemy import select

from ling import worker
from ling.domains.identity.service import IdentityService
from ling.infra.db import session_scope
from ling.infra.models import MemoryRow, Message, OutboxEvent
from tests.integration.conftest import TestEnv
from tests.integration.test_memory_extract_group_gate import _StubRouter
from tests.integration.test_message_recall import _recall_body
from tests.integration.test_onebot_loop import (
    CFG,
    QQ_USER,
    FakeOneBot,
    _event_body,
    _install,
    _post,
    _prompt_for,
)

pytestmark = pytest.mark.w0_web
ALICE = int(QQ_USER)
BOB = 760342
GA, GB = 760343, 760344


async def _ready(env: TestEnv, monkeypatch: pytest.MonkeyPatch) -> None:
    _install(env, FakeOneBot())
    monkeypatch.setattr(worker, "_MEMORY_ROUTER", None)
    monkeypatch.setattr(worker, "get_settings", lambda: env.settings)
    base = "/v1/accounts"
    bind = await env.client.post(
        f"{base}/bind",
        json={
            "connector_instance": CFG.instance_id,
            "external_account_id": QQ_USER,
        },
    )
    assert bind.status_code == 200 and bind.json()["proof"] == "pending"
    async with session_scope() as db:
        assert await IdentityService(db).resolve_account(CFG.instance_id, QQ_USER) is None
    proof = await env.client.post(f"{base}/{bind.json()['account_id']}/prove")
    assert proof.status_code == 200 and proof.json()["proof"] == "proven"


async def _in(env: TestEnv, mid: int, text: str, *, who: int = ALICE, group: int | None = None):
    msg = f"[CQ:at,qq=10001] {text}" if group else text
    fields = {"message_type": "group", "sub_type": "normal", "group_id": group} if group else {}
    body = _event_body(
        message_id=mid,
        user_id=who,
        message=msg,
        raw_message=msg,
        sender={"nickname": "青枝", "card": "青枝"},
        **fields,
    )
    response = await _post(env, body)
    assert response.status_code == 200 and response.json()["accepted"], response.text
    return response.json()


async def _outbox(turn_id):
    async with session_scope() as db:
        return dict(
            (
                await db.scalars(
                    select(OutboxEvent.payload).where(
                        OutboxEvent.topic == "memory.extract",
                        OutboxEvent.payload["turn_id"].as_string() == turn_id,
                    )
                )
            ).one()
        )


async def _lib(env, query):
    response = await env.client.get("/v1/memory", params={"view": "library", "q": query})
    assert response.status_code == 200, response.text
    return response.json()["memories"]


async def test_private_learning_recall_and_cross_audience_negatives(
    logged_in: TestEnv,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    env = logged_in
    await _ready(env, monkeypatch)
    secret, in_group = "琥珀陶笛", "海蓝口琴"
    learned = await _in(env, 1101, f"我喜欢{secret}")
    packet = await _outbox(learned["turn_id"])
    assert (
        packet["subject_id"] == env.subject_id and packet["source_visibility"] == "subject_private"
    )
    assert await worker.drain_outbox(limit=1, only_topic="memory.extract") == 1
    assert any(r["kind"] == "assertion" and secret in r["text"] for r in await _lib(env, secret))
    async with session_scope() as db:
        for m in (
            await db.scalars(select(Message).where(Message.turn_id == learned["turn_id"]))
        ).all():
            m.created_at -= timedelta(days=2)
    ordinary = await _prompt_for(await _in(env, 1102, "早上好"))
    assert all(secret not in m["content"] for m in ordinary["messages"])
    found = await _prompt_for(await _in(env, 1103, "你还记得我喜欢什么乐器吗？陶笛？"))
    assert any(secret in m["content"] and m["lane"] == "evidence" for m in found["messages"])

    # Keep nickname identical but establish a different known person by their QQ account.
    async with session_scope() as db:
        ident = IdentityService(db)
        other = await ident.create_user(username="synthetic_reed_player", password="test-password")
        await ident.bind_account(
            subject_id=other.subject_id,
            connector_instance=CFG.instance_id,
            external_account_id=str(BOB),
            proof="proven",
        )
        assert other.subject_id != env.subject_id
    peer = await _prompt_for(await _in(env, 1104, "你还记得我喜欢什么乐器吗？陶笛？", who=BOB))
    assert all(secret not in m["content"] for m in peer["messages"])

    ga = await _in(env, 1105, f"我喜欢{in_group}", group=GA)
    ga_payload = await _outbox(ga["turn_id"])
    assert ga_payload["source_visibility"] == "group_scope"
    await worker.drain_outbox(limit=20, only_topic="memory.extract")
    async with session_scope() as db:
        fact = await db.scalar(select(MemoryRow).where(MemoryRow.turn_id == ga["turn_id"]))
        assert (
            fact is not None
            and in_group in fact.text
            and fact.source_window_id == ga_payload["window_id"]
        )
    ga_prompt = await _prompt_for(ga)
    gb_prompt = await _prompt_for(await _in(env, 1106, "之前提到的乐器是什么？", group=GB))
    assert all(secret not in m["content"] for p in (ga_prompt, gb_prompt) for m in p["messages"])
    assert all(in_group not in m["content"] for m in gb_prompt["messages"])


@pytest.mark.parametrize("run_before", [False, True], ids=["before-extract", "after-extract"])
async def test_platform_recall_fences_worker_replay_and_library(
    logged_in: TestEnv,
    monkeypatch: pytest.MonkeyPatch,
    run_before: bool,
) -> None:
    env = logged_in
    await _ready(env, monkeypatch)
    text = "珊瑚积木"
    sent = await _in(env, 1201, "我喜欢" + text)
    payload = await _outbox(sent["turn_id"])
    if run_before:
        assert await worker.drain_outbox(limit=1, only_topic="memory.extract") == 1
        assert any(text in m["text"] for m in await _lib(env, text))
    recall = await _post(env, _recall_body(message_id=1201, user_id=ALICE))
    assert recall.status_code == 200 and recall.json()["accepted"], recall.text
    await worker.handle_memory_extract(payload)
    await worker.handle_memory_extract(payload)
    assert not await _lib(env, text)
    if not run_before:
        async with session_scope() as db:
            assert not await db.scalar(
                select(MemoryRow.id).where(MemoryRow.turn_id == sent["turn_id"])
            )
    # Seen-before-withdrawal chat context may keep a labeled transcript. An audited transcript
    # is not permission to re-inject that source as durable memory.
    snapshot = await _prompt_for(await _in(env, 1202, "还记得我喜欢哪种积木吗？"))
    assert all(text not in m["content"] for m in snapshot["messages"] if m["lane"] == "evidence")


class MissingSecondPreference(AssertionError):
    """Only the reproduced first-value-wins signature is an expected baseline failure."""


@pytest.mark.xfail(
    strict=True,
    raises=MissingSecondPreference,
    reason="e3c525d deduplicates two distinct likes by (turn, slot, phase)",
)
@pytest.mark.parametrize("use_model", [False, True], ids=["local-fallback", "model-candidates"])
async def test_two_grounded_preferences_in_same_turn_survive_retries(
    logged_in: TestEnv,
    monkeypatch: pytest.MonkeyPatch,
    use_model: bool,
) -> None:
    env = logged_in
    await _ready(env, monkeypatch)
    values = ["柚子茶", "乌龙茶"]
    evidence = "我喜欢柚子茶，也喜欢乌龙茶。" if use_model else "我喜欢柚子茶，我喜欢乌龙茶。"
    candidates = [
        {"slot": "likes", "value": v, "attribution": "user", "confidence": 0.95} for v in values
    ]
    router = _StubRouter(json.dumps(candidates, ensure_ascii=False))
    if use_model:
        monkeypatch.setattr(worker, "_MEMORY_ROUTER", router)
        monkeypatch.setattr(worker, "_SECRET_CACHE_REVISION", 0)
    from ling.domains.memory.extract import fallback_candidates, gate, parse_candidates

    parsed = parse_candidates(router._text) if use_model else fallback_candidates(evidence)
    assert [c.value for c in gate(parsed, user_text=evidence).accepted] == values
    sent = await _in(env, 1301, evidence)
    payload = await _outbox(sent["turn_id"])
    assert await worker.drain_outbox(limit=1, only_topic="memory.extract") == 1
    await worker.handle_memory_extract(payload)
    if use_model:
        assert len(router.seen) == 2 and all(r["profile"] == "memory.extract" for r in router.seen)
    async with session_scope() as db:
        rows = (
            await db.scalars(
                select(MemoryRow.value).where(
                    MemoryRow.turn_id == sent["turn_id"], MemoryRow.slot == "likes"
                )
            )
        ).all()
    if rows == [values[0]]:
        raise MissingSecondPreference(f"got {rows}, expected both of {values}")
    assert sorted(rows) == sorted(values), (
        "distinct supported preferences must not collide on outbox replay"
    )


@pytest.mark.parametrize("reverse", [False, True], ids=["ordered", "new-event-first"])
async def test_qq_correction_obeys_message_time_then_selective_forget(
    logged_in: TestEnv,
    monkeypatch: pytest.MonkeyPatch,
    reverse: bool,
) -> None:
    from ling.contracts.v1 import Visibility
    from ling.domains.memory.service import MemoryService

    env = logged_in
    await _ready(env, monkeypatch)
    old, new, control = "青羽镇", "松湾镇", "草莓果酱"
    first = await _in(env, 1401, f"我住在{old}")
    second = await _in(env, 1402, f"刚才我说错了，我住在{new}。")
    separate = await _in(env, 1403, f"我喜欢{control}")
    events = [await _outbox(m["turn_id"]) for m in (first, second, separate)]
    for idx in [1, 0, 2, 0] if reverse else [0, 1, 2, 0]:
        await worker.handle_memory_extract(events[idx])

    async with session_scope() as db:
        rows = {
            r.value: r
            for r in (
                await db.scalars(
                    select(MemoryRow).where(
                        MemoryRow.subject_id == env.subject_id,
                        MemoryRow.slot == "lives_in",
                    )
                )
            ).all()
        }
        assert set(rows) == {old, new}
        assert rows[old].retracted and not rows[new].retracted
        assert rows[old].superseded_by == rows[new].id and rows[new].supersedes == rows[old].id
        result = await MemoryService(db).recall(
            subject_id=env.subject_id,
            query="我现在住哪里？",
            fact_slot="lives_in",
            visibility_allow={Visibility.subject_private},
        )
        assert [r.memory_id for r in result.hits] == [rows[new].id]
        target = rows[new].id
    forgotten = await env.client.post(f"/v1/memory/{target}/forget")
    assert forgotten.status_code == 200, forgotten.text
    for pkt in events:
        await worker.handle_memory_extract(pkt)
    assert not await _lib(env, new)
    assert any(control in r["text"] for r in await _lib(env, control))
    async with session_scope() as db:
        currents = await MemoryService(db).recall(
            subject_id=env.subject_id,
            query="我现在住哪里？",
            fact_slot="lives_in",
            visibility_allow={Visibility.subject_private},
        )
        assert not currents.hits
