"""A linked account can borrow a quote only while the particular grant still holds."""

import pytest
from sqlalchemy import select

from ling import worker
from ling.domains.consent.service import ConsentService
from ling.infra.db import session_scope
from ling.infra.models import ActorAccount, Message
from ling.kernel.living_effects import TOPIC
from ling.kernel.pending_reply import projections_current
from tests.integration import test_onebot_loop as connector
from tests.integration.test_awareness_isolation import _set_mode
from tests.integration.test_exchange_reflection import SUBJECT, configure, exchange  # noqa: F401
from tests.integration.test_independent_onebot import _consent
from tests.integration.test_self_account import FIRST, _prompt, _read

pytestmark = pytest.mark.w0_web
SCOPE = "memory.cross_device"


@pytest.mark.parametrize("change", ["none", "mode", "withdraw", "renew", "rebind"])
async def test_an_im_statement_needs_current_permission_on_web(exchange, change):  # noqa: F811
    env, web, model = exchange
    await configure(env, "follow")
    connector._install(env, connector.FakeOneBot())
    await connector._bind(env)
    await _set_mode(env, "continuous")
    model.reply = FIRST
    response = await connector._post(env, connector._event_body(message=SUBJECT, raw_message=SUBJECT))
    assert response.json()["delivered"]
    async with session_scope() as db:
        window = (await db.scalars(select(Message.window_id).filter_by(
            turn_id=response.json()["turn_id"], role="actor",
        ))).one()
    await worker.drain_outbox(only_topic="memory.extract")
    while claim := await worker.claim_next_outbox_event(only_topic=TOPIC):
        assert await worker._run_claim(claim)

    assert FIRST in (await _prompt(env, window))[0]
    assert not (await _read(env, web))["entries"] and FIRST not in (await _prompt(env, web))[0]
    await _consent(env, SCOPE)
    before, refs = await _prompt(env, web)
    assert FIRST in before and any(r.startswith("speech_share:") for r in refs)
    assert [word["quote"] for word in (await _read(env, web))["entries"]] == [FIRST]
    if change == "mode":
        await _set_mode(env, "per_window")
    if change in ("withdraw", "renew"):
        await _consent(env, SCOPE, granted=False)
        if change == "renew":
            await _consent(env, SCOPE)
    if change == "rebind":
        async with session_scope() as db:
            binding = (await db.scalars(select(ActorAccount).filter_by(subject_id=env.subject_id))).one()
            binding.consent_revision = (await ConsentService(db).get(env.subject_id, SCOPE)).revision
    async with session_scope() as db:
        assert await projections_current(
            db, sources=refs, window_id=web, subject_id=env.subject_id,
        ) == (change == "none")
    assert (FIRST in (await _prompt(env, web))[0]) == (change in {"none", "renew"})
    assert FIRST in (await _prompt(env, window))[0]
