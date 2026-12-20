"""A failed file write must not require running the private reflection model twice."""

import pytest
from sqlalchemy import select

from ling import worker
from ling.domains.persona.self_canon import SelfCanonStore
from ling.infra.db import session_scope
from ling.infra.models import Message, OutboxEvent, utcnow
from ling.kernel import living_effects
from tests.integration import test_onebot_loop as connector
from tests.integration.test_exchange_reflection import SUBJECT, configure, exchange  # noqa: F401

pytestmark = pytest.mark.w0_web


@pytest.mark.parametrize("changed", ["retry", "policy", "recall"])
async def test_statement_recovery_rechecks_permission_without_sending_again(exchange, monkeypatch, changed):  # noqa: F811
    env, _, model = exchange
    await configure(env, "follow")
    fake = connector.FakeOneBot()
    connector._install(env, fake)
    await connector._bind(env)
    model.reply = "我喜欢蓝莓汽水。"
    response = await connector._post(env, connector._event_body(message=SUBJECT, raw_message=SUBJECT))
    assert response.json()["delivered"]
    store = SelfCanonStore(env.settings.data_dir)
    assert not store.list_active(env.settings.actor_id, subject_id=env.subject_id)
    calls = []

    def fail(**kwargs):
        calls.append(kwargs["source_message_id"])
        raise OSError("unavailable")

    with monkeypatch.context() as patch:
        patch.setattr(living_effects, "remember_self_statements", fail)
        claim = await worker.claim_next_outbox_event(only_topic="memory.extract")
        assert claim and await worker._run_claim(claim)
    message_id, = calls
    prompts = list(model.prompts)
    async with session_scope() as db:
        rows = list(await db.scalars(select(OutboxEvent).filter_by(topic=living_effects.TOPIC)))
        statement, = [row for row in rows if row.payload.get("statement_only")]
        assert statement.state == "pending" and "蓝莓" not in str(statement.payload)
        row = await db.get_one(Message, message_id)
        assert row.turn_id == response.json()["turn_id"] and row.delivery_confirmed_at
        if changed == "recall":
            row.recalled_at = utcnow()
    if changed == "policy":
        await configure(env, "disabled")
    while claim := await worker.claim_next_outbox_event(only_topic=living_effects.TOPIC):
        assert await worker._run_claim(claim)
    entries = store.list_active(env.settings.actor_id, subject_id=env.subject_id)
    assert [item.source_message_id for item in entries] == ([message_id] if changed == "retry" else [])
    assert prompts == model.prompts and len(fake.sent) == 1
