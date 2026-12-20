"""Use the real turn, outbox, fake platform and reconciliation, including unsettled results."""

import json

import pytest
from sqlalchemy import select

from ling import worker
from ling.contracts.v1 import DeliveryState
from ling.domains.persona.living_state import LIVING_STATE_FILENAME, LivingStateStore
from ling.domains.relationship.strata import SharedSymbol
from ling.infra.db import session_scope
from ling.infra.models import DeliveryReceiptRow, Message, Operation, OutboxEvent, Turn, utcnow
from ling.kernel.living_effects import TOPIC
from tests.integration import test_attention_reply_delivery as groups
from tests.integration import test_outbound_delivery_hardening as im
from tests.integration.test_attention_polling import _seed_unseen
from tests.integration.test_group_late_receipts import _reconcile
from tests.integration.test_turn_living_effects import ANSWER, INPUT, _counts, _symbols
from tests.integration.test_unsent_draft_outcomes import THOUGHT, _draft, _record

pytestmark = pytest.mark.w0_web
FIRST = "我听着呢。"
SECOND = THOUGHT + ANSWER


async def _drain():
    while claim := await worker.claim_next_outbox_event(only_topic=TOPIC):
        assert await worker._run_claim(claim)


def _setup(env, monkeypatch):
    monkeypatch.setattr(worker, "get_settings", lambda: env.settings)
    monkeypatch.setattr("ling.config.get_settings", lambda: env.settings)
    monkeypatch.setattr("ling.capabilities.chunking.PART_DELAY_SECONDS", 0)
    monkeypatch.setattr("ling.domains.goals.delivery_reconcile.RECONCILE_PAUSE_SECONDS", 0)
    return _symbols(env)


async def _send(env, monkeypatch, failed=0, retcode=1200):
    store = _setup(env, monkeypatch)
    fake = im._FakeOneBot(fail_sends={failed}, retcode=retcode)
    im._install(env, fake)
    await im._bind(env)
    _draft(env)
    body, router = await im._post_with_text(env, FIRST + "\n\n" + SECOND, INPUT, message_id=801)
    count = failed - 1 if failed else 2
    assert body["parts_total"] == 2 and body["parts_sent"] == count
    assert fake.texts() == [FIRST, SECOND][:failed or 2]
    assert any(THOUGHT in m.content for m in router.prompts[-1])
    async with session_scope() as db:
        row = (await db.scalars(select(Message).filter_by(turn_id=body["turn_id"], role="actor"))).one()
        assert bool(row.delivery_confirmed_at) is bool(count)
    return store, fake, row.id


def _battery(env):
    state = LivingStateStore(env.settings.data_dir / LIVING_STATE_FILENAME).get(env.settings.actor_id)
    assert state
    return state.social_battery


@pytest.mark.parametrize("failed,code", [(1, 100), (1, 1200), (2, 100), (2, 1200)])
async def test_platform_before_confirmation(logged_in, monkeypatch, failed, code):
    env = logged_in
    store, _, message_id = await _send(env, monkeypatch, failed, code)
    await _drain()
    assert _counts(store, env) == {"小雨伞": 1, "蓝莓汽水": 0}
    assert (_battery(env) < 0.85) is (failed == 2)
    draft = await _record(env)
    assert draft["selected_for_prompt"] and not draft["mentioned"]
    async with session_scope() as db:
        packets = [job.payload for job in await db.scalars(select(OutboxEvent).filter_by(topic=TOPIC))]
    assert any(packet.get("message_id") == message_id for packet in packets)
    assert all(text not in json.dumps(packets, ensure_ascii=False) for text in (THOUGHT, INPUT, ANSWER))


@pytest.mark.parametrize("late", [True, False])
async def test_contiguous_delivery_promotes_only_confirmed_text(logged_in, monkeypatch, late):
    env = logged_in
    store, fake, _ = await _send(env, monkeypatch, 2 if late else 0)
    await _drain()
    battery = _battery(env)
    async with session_scope() as db:
        first = await db.scalar(select(Operation).filter_by(kind="delivery").order_by(Operation.created_at))
        assert first.payload.get("target_instance_id") == "default"
        assert first.payload.get("onebot_account")
        assert any(job.payload.get("ordinal") == 1 for job in await db.scalars(
            select(OutboxEvent).filter_by(topic=TOPIC)
        ))
    assert battery < 0.85
    if late:
        assert not (await _record(env))["mentioned"]
        assert _counts(store, env)["蓝莓汽水"] == 0
        async with session_scope() as db:
            op = (await db.scalars(select(Operation).filter_by(kind="delivery", state="uncertain"))).one()
            op.payload = {**op.payload, "reconcile_next_at": None}
        await _reconcile(monkeypatch, op.id, DeliveryState.delivered)
        await _drain()
    assert (await _record(env))["mentioned"]
    assert _counts(store, env) == {"小雨伞": 1, "蓝莓汽水": 1}
    assert _battery(env) == battery
    assert fake.texts() == [FIRST, SECOND]


@pytest.mark.parametrize("fault", ["gap", "attempt", "withdrawn", "target", "body", "instance", "account", "missing"])
async def test_stale_or_gapped_proof_cannot_express_the_tail(logged_in, monkeypatch, fault):
    env = logged_in
    store, _, message_id = await _send(env, monkeypatch)
    async with session_scope() as db:
        row = await db.get_one(Message, message_id)
        first, second = sorted(await db.scalars(select(Operation).filter_by(kind="delivery")),
                               key=lambda op: op.payload["part_ordinal"])
        if fault == "gap":
            receipt = (await db.scalars(select(DeliveryReceiptRow).filter_by(operation_id=first.id))).one()
            receipt.state = "failed"
        elif fault == "attempt":
            (await db.get_one(Turn, row.turn_id)).attempt += 1
        elif fault == "withdrawn":
            row.recalled_at = utcnow()
        elif fault == "target":
            second.payload = {**second.payload, "window_ref": "wrong"}
        elif fault == "instance":
            second.payload = {**second.payload, "target_instance_id": "incorrect"}
        elif fault == "account":
            second.payload = {**second.payload, "onebot_account": "incorrect"}
        elif fault == "missing":
            second.payload = {k: v for k, v in second.payload.items() if k != "target_instance_id"}
        else:
            second.payload = {**second.payload, "text_digest": "incorrect"}
    await _drain()
    assert not (await _record(env))["mentioned"]
    assert _counts(store, env) == {"小雨伞": 1, "蓝莓汽水": 0}
    if fault in {"gap", "attempt", "withdrawn"}:
        assert _battery(env) == pytest.approx(0.85)


@pytest.mark.parametrize("failed", [True, False])
async def test_staged_reply_uses_only_its_group(logged_in, monkeypatch, failed):
    env = logged_in
    store = _setup(env, monkeypatch)
    _, connector = groups._install(monkeypatch, reply=ANSWER, fail=failed)
    wid = await groups._group_window(env)
    source, = await _seed_unseen(wid, [INPUT], senders=[env.subject_id])
    other = await groups._group_window(env, title="onebot:group:222")
    foreign, = await _seed_unseen(other, [INPUT], senders=[env.subject_id])
    async with session_scope() as db:
        (await db.get_one(Message, foreign)).attention_state = "seen"
    for key, ref in [("local", source), ("foreign", foreign)]:
        store.upsert_symbol(SharedSymbol(
            key, env.subject_id, "group_scope", "蓝莓汽水", "日常", 0, None, [f"message:{ref}"],
        ))
    await worker.handle_attention_tick({})
    assert connector.attempted == 1
    assert [m.text for m in connector.sent] == ([] if failed else [ANSWER])
    await _drain()
    hits = {s.symbol_id: s.hit_count for s in store.list_symbols(env.subject_id)}
    assert hits == {"local": int(not failed), "foreign": 0, "蓝莓汽水": 0, "小雨伞": 0}


@pytest.mark.parametrize("outcome", ["sent", "checking", "ack_lost", "changed"])
async def test_deferred_receipt_does_not_repeat_the_original_input(logged_in, monkeypatch, outcome):
    from tests.integration import test_onebot_deferred_reply as flow

    env = logged_in
    store = _setup(env, monkeypatch)
    for phrase in ("拿不定主意", "原问题"):
        store.upsert_symbol(SharedSymbol(
            phrase, env.subject_id, "subject_private", phrase, "日常", 0, None, [],
        ))
    await flow.test_onebot_deferred_reply_rechecks_current_input_and_real_receipt(env, monkeypatch, outcome)
    await _drain()
    hits = _counts(store, env)
    # Two independent inbound messages have the same text. A continuation is not a third one.
    assert hits["拿不定主意"] == 2
    assert hits["原问题"] == int(outcome in {"sent", "checking"})


@pytest.mark.parametrize("late", [DeliveryState.failed, DeliveryState.delivered])
async def test_group_receipt_replay_never_recharges_or_uses_the_sealed_suffix(logged_in, monkeypatch, late):
    from ling.kernel.living_effects import queue_confirmed
    from tests.integration.test_group_late_receipts import _unknown

    env = logged_in
    store = _setup(env, monkeypatch)
    fake, op_id, row_id, window_id = await _unknown(env, monkeypatch, failed=2)
    async with session_scope() as db:
        source = (await db.scalars(select(Message).filter_by(window_id=window_id, role="user"))).one()
        assert source.sender_subject_id == env.subject_id
    for phrase in ("第一句", "第二句"):
        store.upsert_symbol(SharedSymbol(
            phrase, env.subject_id, "group_scope", phrase, "日常", 0, None, [f"message:{source.id}"],
        ))
    await _drain()
    hits = _counts(store, env)
    assert (hits["第一句"], hits["第二句"]) == (1, 0)
    battery = _battery(env)
    await _reconcile(monkeypatch, op_id, late)
    await _drain()
    hits = _counts(store, env)
    assert (hits["第一句"], hits["第二句"]) == (1, int(late == DeliveryState.delivered))
    assert battery == _battery(env) and battery < 0.85
    paths = (store.path, env.settings.data_dir / LIVING_STATE_FILENAME)
    before = [p.read_bytes() for p in paths]
    async with session_scope() as db:
        row = await db.get_one(Message, row_id)
        assert ("第二句" in row.text) == (late == DeliveryState.delivered)
        await queue_confirmed(db, row)
        await queue_confirmed(db, row)
    assert not await worker.claim_next_outbox_event(only_topic=TOPIC)
    assert [p.read_bytes() for p in paths] == before and len(fake.sent) == 2
