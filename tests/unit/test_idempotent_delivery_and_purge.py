"""Behavior checks for delivery claims, local purge, and final IM output."""

from __future__ import annotations

import asyncio
import json
from concurrent.futures import ThreadPoolExecutor
from dataclasses import replace
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import pytest

from ling.domains.goals import service as goals
from ling.domains.memory.local_purge import purge_local_subject_state
from ling.domains.memory.purge import purge_subject
from ling.domains.relationship import continuity
from ling.kernel import outbound_hygiene, turn
from ling.kernel.idempotent_delivery import (
    DeliveryLedgerStore,
    PreSendAuthSnapshot,
    is_billing_safe_failover,
    verify_pre_send_auth,
)


@pytest.mark.parametrize(
    ("change", "reason"),
    [
        ({"message_withdrawn": True}, "message_withdrawn"),
        ({"connection_alive": False}, "connection_lost"),
        ({"current_persona_id": "persona-other"}, "persona_drift"),
        ({"current_window_id": "window-other"}, "window_drift"),
    ],
)
def test_pre_send_auth_refuses_each_independent_change(change, reason):
    snapshot = PreSendAuthSnapshot(
        expected_persona_id="persona-first",
        current_persona_id="persona-first",
        expected_window_id="window-first",
        current_window_id="window-first",
    )
    assert verify_pre_send_auth(PreSendAuthSnapshot())[0]
    assert verify_pre_send_auth(snapshot)[0]
    assert verify_pre_send_auth(replace(snapshot, **change)) == (False, reason)


def test_unknown_timeout_and_sent_stay_blocked_across_reopens(tmp_path):
    path = tmp_path / "delivery.json"
    ledger = DeliveryLedgerStore(path)
    assert ledger.begin_attempt("maybe-delivered", kind="reply")[0]
    assert DeliveryLedgerStore(path).begin_attempt("maybe-delivered", kind="reply") == (
        False, "inflight"
    )
    ledger.mark_unknown_timeout("maybe-delivered", "read_timeout")
    ledger.mark_failed_retryable("maybe-delivered", "late_error")
    assert DeliveryLedgerStore(path).begin_attempt("maybe-delivered", kind="reply") == (
        False, "unknown_timeout"
    )

    assert ledger.begin_attempt("retry", kind="reply")[0]
    ledger.mark_failed_retryable("retry", "connect_error")
    assert DeliveryLedgerStore(path).begin_attempt("retry", kind="reply")[0]
    ledger.mark_sent("retry")
    assert DeliveryLedgerStore(path).begin_attempt("retry", kind="reply") == (False, "sent")


def test_recovery_only_changes_inflight_and_never_replays_it(tmp_path):
    path = tmp_path / "delivery.json"
    before_restart = DeliveryLedgerStore(path)
    for key in ("running-one", "running-two", "maybe-delivered"):
        assert before_restart.begin_attempt(key, kind="reply")[0]
    before_restart.mark_unknown_timeout("maybe-delivered", "read_timeout")

    after_restart = DeliveryLedgerStore(path)
    assert after_restart.recover_interrupted_on_startup() == 2
    reopened = DeliveryLedgerStore(path)
    assert reopened.recover_interrupted_on_startup() == 0
    for key in ("running-one", "running-two"):
        assert reopened.begin_attempt(key, kind="reply") == (False, "interrupted")
    assert reopened.begin_attempt("maybe-delivered", kind="reply") == (False, "unknown_timeout")
    assert reopened.begin_attempt("fresh", kind="reply")[0]


def test_only_one_concurrent_claim_per_key(tmp_path):
    path = tmp_path / "delivery.json"

    def claim(_):
        return DeliveryLedgerStore(path).begin_attempt("same", kind="reply")[0]

    with ThreadPoolExecutor(max_workers=8) as workers:
        assert sum(workers.map(claim, range(16))) == 1


@pytest.mark.parametrize("status", [401, 403, 429])
def test_only_known_precharge_http_failures_allow_failover(status):
    assert is_billing_safe_failover(status_code=status)
    assert not is_billing_safe_failover(status_code=status, is_timeout=True)
    assert not is_billing_safe_failover(status_code=status, post_charge=True)


def test_connection_failover_requires_no_timeout_or_charge():
    assert is_billing_safe_failover(status_code=None, is_connect_error=True)
    assert not is_billing_safe_failover(status_code=None, is_connect_error=True, is_timeout=True)
    assert not is_billing_safe_failover(status_code=None, is_connect_error=True, post_charge=True)
    for status in (None, 200, 202, 299, 400, 404, 500, 504):
        assert not is_billing_safe_failover(status_code=status)
    for status in (200, 299, 400):
        assert not is_billing_safe_failover(status_code=status, is_connect_error=True)


def test_local_purge_physically_removes_only_one_subject(tmp_path):
    own = {"subject_id": "subject-a", "value": "remove"}
    other = {"subject_id": "subject-b", "value": "keep"}
    actor_loop = {**own, "owner": "actor", "value": "keep-arc"}
    other_loop = {**other, "owner": "user"}
    public_canon = {**own, "visibility": "actor_public", "value": "keep-canon"}
    other_canon = {**other, "visibility": "subject_private"}
    before = {
        "open_loops.json": {"version": 1, "loops": [{**own, "owner": "user"}, actor_loop, other_loop]},
        "relationship_strata.json": {
            "symbols": [own, other],
            "milestones": [own, other],
            "temperatures": {"subject-a": own, "subject-b": other},
        },
        "unsent_drafts.json": {"drafts": {"subject-a": own, "subject-b": other}},
        "living_state.json": {"global_mood": "calm", "subject_moods": {"subject-a": own, "subject-b": other}},
        "self_canon.json": {"entries": [{**own, "visibility": "subject_private"}, public_canon, other_canon]},
        "mention_policies.json": {"subject-a": {"first": "tone_only"}, "subject-b": {"second": "direct"}},
    }
    for filename, payload in before.items():
        (tmp_path / filename).write_text(json.dumps(payload), encoding="utf-8")

    assert purge_local_subject_state(tmp_path, subject_id="subject-a") == {
        "open_loops.json": 1,
        "relationship_strata.json": 3,
        "unsent_drafts.json": 1,
        "living_state.json": 1,
        "self_canon.json": 1,
        "mention_policies.json": 1,
    }
    expected = {
        "open_loops.json": {"version": 1, "loops": [actor_loop, other_loop]},
        "relationship_strata.json": {
            "symbols": [other],
            "milestones": [other],
            "temperatures": {"subject-b": other},
        },
        "unsent_drafts.json": {"drafts": {"subject-b": other}},
        "living_state.json": {"global_mood": "calm", "subject_moods": {"subject-b": other}},
        "self_canon.json": {"entries": [public_canon, other_canon]},
        "mention_policies.json": {"subject-b": {"second": "direct"}},
    }
    for filename, payload in expected.items():
        assert json.loads((tmp_path / filename).read_text(encoding="utf-8")) == payload

    missing_dir = tmp_path / "missing"
    assert purge_local_subject_state(tmp_path, subject_id="subject-a") == dict.fromkeys(before, 0)
    assert purge_local_subject_state(missing_dir, subject_id="subject-a") == dict.fromkeys(before, 0)
    assert not missing_dir.exists()


@pytest.mark.parametrize("mode", ["enabled", "disabled", "corrupt_sibling"])
async def test_purge_subject_retries_incomplete_local_cleanup(tmp_path, monkeypatch, mode):
    tombstone = SimpleNamespace(id="purge-a", subject_id="subject-a", state="pending", generation=1)
    session = AsyncMock()
    session.get.return_value = tombstone
    session.execute.return_value = SimpleNamespace(rowcount=0, scalars=list)
    session.scalars.return_value = []
    monkeypatch.setattr(goals, "forget_conversation_commitments", AsyncMock())

    state = tmp_path / "living_state.json"
    state.write_text('{"subject_moods": {"subject-a": {}, "subject-b": {}}}', encoding="utf-8")
    if mode == "corrupt_sibling":
        (tmp_path / "open_loops.json").write_text("{", encoding="utf-8")
    options = {} if mode == "disabled" else {"data_dir": tmp_path}
    from ling.domains.memory import purge

    failure = AsyncMock()
    monkeypatch.setattr(purge, "_record_purge_failure", failure)
    if mode == "corrupt_sibling":
        with pytest.raises(purge.MemoryPurgeError, match="可以重试"):
            await purge_subject(session, tombstone_id=tombstone.id, **options)
        session.rollback.assert_awaited_once()
        failure.assert_awaited_once_with(session, tombstone_id=tombstone.id, error_code="ExceptionGroup")
        return

    result = await purge_subject(session, tombstone_id=tombstone.id, **options)

    assert result.state == tombstone.state == "done"
    moods = json.loads(state.read_text(encoding="utf-8"))["subject_moods"]
    assert moods == ({"subject-a": {}, "subject-b": {}} if mode == "disabled" else {"subject-b": {}})
    if mode == "enabled":
        assert result.details["local_living_state_deleted"] == 1


@pytest.mark.parametrize(
    ("channel", "hygiene_raises", "expected"),
    [
        ("onebot", False, "hello"),
        ("web", False, "**hello**\nOutput stopped."),
        ("onebot", True, "**hello**\nOutput stopped."),
    ],
)
async def test_final_im_text_is_clean_before_storage_and_event(
    monkeypatch, channel, hygiene_raises, expected
):
    coordinator = turn.TurnCoordinator(
        router=Mock(), actor_id="actor", persona_id="persona", cancels=turn.CancelRegistry(),
        display_name="Actor",
    )
    monkeypatch.setattr(coordinator, "_bind_snapshot_message", AsyncMock())
    monkeypatch.setattr(continuity, "reply_boundaries", AsyncMock(return_value=[]))
    monkeypatch.setattr(turn, "ActorSequencer", Mock(return_value=SimpleNamespace(commit_event=AsyncMock())))
    if hygiene_raises:
        monkeypatch.setattr(outbound_hygiene, "run_outbound_hygiene", Mock(side_effect=RuntimeError))

    async def add_message(window_id, *, text, **kwargs):
        return SimpleNamespace(
            message_id="message",
            to_contract=lambda: SimpleNamespace(model_dump=lambda **_: {"text": text}),
        )

    conversation = SimpleNamespace(
        session=AsyncMock(),
        get_window_for_turn=AsyncMock(return_value=SimpleNamespace(channel=channel)),
        add_message=AsyncMock(side_effect=add_message),
        set_turn_state=AsyncMock(),
    )
    settlement = turn.TurnSettlement(turn.ReplyReceiptTarget("window", "turn", 1, None), asyncio.Queue())
    await coordinator._finalize(
        conversation=conversation, window_id="window", subject_id="subject", turn_id="turn",
        delivered="**hello**\nOutput stopped.", target_label=None, stopped=True, error=None,
        settlement=settlement,
    )
    assert conversation.add_message.await_args.kwargs["text"] == expected
    assert settlement.queue.empty()
    assert settlement.result.data["message"]["text"] == expected
