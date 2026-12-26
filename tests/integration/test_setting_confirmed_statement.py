"""A scoped platform quote is readable only while delivery and its origin can be verified."""

import pytest
from sqlalchemy import select

from ling import worker
from ling.domains.awareness.service import AwarenessService, IsolationMode
from ling.domains.consent.service import ConsentService
from ling.domains.persona.self_canon import SELF_CANON_FILENAME
from ling.infra.db import session_scope
from ling.infra.models import Message, utcnow
from ling.kernel.living_effects import TOPIC
from ling.kernel.relationship_setting import PREFIX
from tests.integration import test_onebot_loop as connector
from tests.integration.test_exchange_reflection import SUBJECT, configure, exchange  # noqa: F401
from tests.integration.test_relationship_settings import BASE, save
from tests.integration.test_self_account import FIRST, _prompt, _read

pytestmark = pytest.mark.w0_web

NOTE = "过去是同桌"


@pytest.mark.parametrize("state", ["normal", "clear", "recall", "unlinked", "before", "withdraw", "disabled"])
async def test_confirmed_quote_with_a_setting_still_uses_its_original_window(exchange, state):  # noqa: F811
    env, web, model = exchange
    await configure(env, "follow")
    fake = connector.FakeOneBot()
    connector._install(env, fake)
    await connector._bind(env)
    async with session_scope() as db:
        await ConsentService(db).grant(subject_id=env.subject_id, scope="memory.cross_device")
        await AwarenessService(db).set_mode(env.subject_id, IsolationMode.continuous)
    url = BASE + "person/" + env.subject_id
    assert (await save(env.client, url, NOTE)).status_code == 200
    model.reply = FIRST
    response = await connector._post(env, connector._event_body(message=SUBJECT, raw_message=SUBJECT))
    assert response.json()["delivered"], response.text
    async with session_scope() as db:
        reply = (await db.scalars(select(Message).filter_by(
            turn_id=response.json()["turn_id"], role="actor",
        ))).one()
        window = reply.window_id
        assert reply.delivery_confirmed_at and any(ref.startswith(PREFIX) for ref in reply.context_sources)
    if state == "disabled":
        await configure(env, "disabled")
    if state == "before":
        assert (await save(env.client, url)).status_code == 200
    claim = await worker.claim_next_outbox_event(only_topic="memory.extract")
    assert claim and await worker._run_claim(claim)
    while claim := await worker.claim_next_outbox_event(only_topic=TOPIC):
        assert await worker._run_claim(claim)
    assert len(fake.sent) == 1
    facts = [prompt for profile, prompt in model.prompts if profile == "memory.extract"]
    if state == "normal":
        assert any(SUBJECT in prompt for prompt in facts)
    assert all(NOTE not in prompt and "蓝莓" not in prompt for prompt in facts)
    assert not (await _read(env, web))["entries"] and not (await _read(env))["entries"]
    if state not in ("before", "disabled"):
        assert [item["quote"] for item in (await _read(env, window))["entries"]] == [FIRST]
        assert FIRST in (await _prompt(env, window))[0]
        data = (env.settings.data_dir / SELF_CANON_FILENAME).read_text()
        assert "蓝莓" not in data and NOTE not in data
    if state == "clear":
        assert (await save(env.client, url)).status_code == 200
    elif state == "recall":
        async with session_scope() as db:
            (await db.get_one(Message, reply.id)).recalled_at = utcnow()
    elif state == "unlinked":
        async with session_scope() as db:
            await ConsentService(db).revoke(subject_id=env.subject_id, scope="memory.cross_device")
    elif state == "withdraw":
        async with session_scope() as db:
            source = (await db.scalars(select(Message).filter_by(turn_id=reply.turn_id, role="user"))).one()
            source.retracted_at = utcnow()
    if state != "normal":
        assert not (await _read(env, window))["entries"]
        assert not any(ref.startswith("past_speech:") for ref in (await _prompt(env, window))[1])
