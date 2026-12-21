"""Only a confirmed delivery may show up as a reply in the operator history."""


async def test_inbound_check_reports_the_confirmed_decision(logged_in):
    from ling import inbound_diagnostics
    from ling.infra.db import session_scope
    from ling.infra.models import Operation
    from ling.infra.security import new_id

    expected = {}
    for decision, status in (
        ("silence", "model_silence"), ("deferred_by_floor", "rule_skip"),
        ("self_recall_recalled", "model_silence"), ("replied", "delivered"), ("failed", "generation_failed"),
        ("deferred", "waiting"), ("stopped", "rule_skip"),
    ):
        turn_id, marker = new_id("turn"), new_id("op")
        async with session_scope() as session:
            session.add(Operation(
                id=marker, kind="turn.checking", state="succeeded", detail=decision,
                actor_id="actor_ling", payload={"turn_id": turn_id},
            ))
        await inbound_diagnostics.publish_inbound(
            scope="test", event_id=turn_id, channel="onebot", is_group=False,
            turn_id=turn_id, status="waiting", reason="turn_checking", pending_id=marker,
        )
        expected[turn_id] = status
    result = await logged_in.client.get("/v1/logs/inbound")
    assert result.status_code == 200
    items = result.json()["items"]
    assert {row["current"]["turn_id"]: row["current"]["status"] for row in items} == expected
    assert all(row["history"][-1]["reason"] == "turn_checking" for row in items)


def test_inbound_summary_does_not_call_checking_a_failed_send(monkeypatch):
    from types import SimpleNamespace
    from unittest.mock import Mock

    from ling.kernel.bridge import BridgeResult
    from ling.kernel.inbound_intake import _log_inbound_behavior

    log = Mock()
    monkeypatch.setattr("ling.audit.behavior_event", log)
    envelope = SimpleNamespace(
        window_ref="onebot:test", external_event_id="test", sender_name="", parts=[], modality="text", media_refs=[],
    )
    for state, expected in (("waiting", "deferred_attention"), ("failed", "reply_not_delivered")):
        result = BridgeResult(
            accepted=True, reason="", decision="reply", processing_status=state,
            processing_reason="turn_checking" if state == "waiting" else "no_deliverable_output",
        )
        _log_inbound_behavior(envelope, result, is_group=False)
        assert log.call_args.kwargs["outcome"] == expected


async def test_deferred_terminal_status_takes_priority_over_last_progress(logged_in):
    from ling import inbound_diagnostics
    from ling.infra.db import session_scope
    from ling.infra.models import DeferredReply
    from ling.infra.security import new_id
    from tests.integration.test_deferred_reply_flow import _schedule, _user_message, _web_window

    await _web_window()
    expected = {}
    for i, (terminal, reason, status) in enumerate([
        ("failed", "no_text:failed", "generation_failed"),
        ("failed", "voice_not_delivered", "send_failed"),
        ("failed", "delivery_failed", "send_failed"),
        ("uncertain", "turn_dispatching", "delivery_unknown"),
        ("uncertain", "turn_checking", "delivery_unknown"),
    ], 1):
        turn_id = new_id("turn")
        await _user_message("win_def", sequence=i)
        reply = await _schedule(input_sequence=i, turn_id=turn_id)
        async with session_scope() as session:
            row = await session.get_one(DeferredReply, reply.id)
            row.state, row.reason = terminal, reason
        await inbound_diagnostics.publish_inbound(
            scope="test", event_id=turn_id, channel="onebot", is_group=False,
            turn_id=turn_id, status="waiting", reason="model_deferred", defer_id=reply.id,
        )
        expected[turn_id] = status
    rows = (await logged_in.client.get("/v1/logs/inbound")).json()["items"]
    assert {r["history"][-1]["turn_id"]: r["current"]["status"] for r in rows} == expected
