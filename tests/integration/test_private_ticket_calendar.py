"""An ordinary QQ private chat does not grant a witness to actor-private calendar facts."""
from datetime import timedelta

import pytest
from sqlalchemy import select

from ling.domains.agenda.service import AgendaService
from ling.domains.identity.service import IdentityService
from ling.domains.presence.service import PresenceService
from ling.infra.db import session_scope
from ling.infra.models import ActivityRow, AttentionTicketRow, Subject, utcnow
from ling.kernel.attention_tickets_runtime import process_due_tickets
from tests.integration import test_attention_tickets as tickets
from tests.integration import test_onebot_loop as ob


@pytest.mark.parametrize(("source", "cleared"), [
    ("private", False), ("private", True), ("ordinary", False), ("ordinary", True),
    ("missing_activity", False), ("ended", False), ("cancelled", False),
    ("legacy_ticket", True), ("absent", False),
])
async def test_ticket_keeps_internal_cadence_but_only_describes_witnessed_scene(
    logged_in, source, cleared, monkeypatch,
) -> None:
    env = logged_in
    ob._simulate_send_intervals(monkeypatch)
    await tickets._setup(env)
    now = utcnow()
    actor = env.settings.actor_id
    async with session_scope() as session:
        session.add(Subject(id="other_person", display_name="小梅"))
        await session.flush()
        await IdentityService(session).bind_account(
            subject_id="other_person", connector_instance=ob.CFG.instance_id,
            external_account_id="97488", proof="proven",
        )
        if source != "absent":
            if source != "missing_activity":
                plan = await AgendaService(session, actor_id=actor).propose_plan(
                    kind="errand", title="不公开的独处安排", start_at=now-timedelta(minutes=2),
                    end_at=now+timedelta(hours=1),
                    source_event_ids=[] if source=="ordinary" else ["life_calendar"],
                    commitment_level="confirmed",
                )
                session.add(ActivityRow(
                    id="source_activity", actor_id=actor, kind="errand", plan_id=plan.plan_id,
                    state="cancelled" if source == "cancelled" else "running",
                    ended_at=now if source == "ended" else None,
                ))
            await PresenceService(session, actor_id=actor).commit_scene(state="errand", activity_id="source_activity")

    text = "午饭后一起看书吗"
    response = await ob._post(env, ob._event_body(message=text, raw_message=text, message_id=97419, user_id=97488))
    body = response.json()
    assert body["decision"] == "deferred_attention"
    # Nonowner and signed connector exercise the same ordinary ticket path as production.
    async with session_scope() as session:
        ticket = await session.scalar(select(AttentionTicketRow))
        assert ticket is not None and ticket.subject_id == "other_person"
        if source == "legacy_ticket":
            ticket.busy_kind = "errand"  # checkpoint from before source-aware ticket projection
        # A stale scene cannot keep the ticket busy. A private live activity still
        # sets its cadence but must leave no reason visible to another person.
        occupied = source in {"private", "ordinary", "legacy_ticket"}
        assert ticket.wait_reason == ("busy" if occupied else "burst")
        if source != "ordinary" and source != "legacy_ticket":
            assert ticket.busy_kind is None
    if cleared:
        await tickets._set_scene(env, None)
    assert await process_due_tickets(env.app, now=ticket.due_at + timedelta(minutes=3)) == ["done"]
    row = (await tickets._rows([text]))[0]
    assert row.turn_id
    prompt = await tickets._prompt_text(row.turn_id)
    assert ("在外面办事" in body["reason"]) is (source == "ordinary")
    assert ("在外面办事" in prompt) is (source == "ordinary")
    if source != "ordinary":
        # Same receipt phrasing as if nobody knew of any current scene.
        assert body["reason"] == "对方可能还在接着说，等说完一起看"
        assert "之前你在忙" not in prompt
        assert "不公开的独处安排" not in prompt
