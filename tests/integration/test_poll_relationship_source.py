"""Poll history is context. Personal relationship events need a speaker's own message."""

from __future__ import annotations

import pytest
from sqlalchemy import select

from ling import worker
from ling.infra.db import session_scope
from ling.infra.models import Message, OutboxEvent, RelationshipEvent, Subject, utcnow
from tests.integration.conftest import TestEnv, publish_group_reply_delivery
from tests.integration.test_attention_polling import _seed_unseen
from tests.integration.test_attention_reply_delivery import _group_window, _install

pytestmark = pytest.mark.w0_web


@pytest.mark.parametrize(
    ("first", "last", "who", "change", "expect"),
    [
        ("今天周日", "明天见", "b", "", False),
        ("其实我不是难过，只是累了", "明天见", "b", "", False),
        ("明天见", "其实我不是难过，只是累了", "b", "", True),
        ("明天见", "其实我不是难过，只是累了", "a", "", True),
        ("其实我不是难过，只是累了", "其实我不是难过，只是累了", "b", "recall", False),
        ("其实我不是难过，只是累了", "其实我不是难过，只是累了", "b", "other", False),
        ("其实我不是难过，只是累了", "其实我不是难过，只是累了", "b", "legacy", False),
        ("其实我不是难过，只是累了", "其实我不是难过，只是累了", "b", "hide", False),
        ("其实我不是难过，只是累了", "其实我不是难过，只是累了", "b", "other_window", False),
        ("其实我不是难过，只是累了", "其实我不是难过，只是累了", "b", "recovery", False),
        ("其实我不是难过，只是累了", "其实我不是难过，只是累了", "b", "other_message", False),
    ],
)
async def test_poll_only_attributes_live_target(
    logged_in: TestEnv, monkeypatch: pytest.MonkeyPatch,
    first: str, last: str, who: str, change: str, expect: bool,
) -> None:
    router, connector = _install(monkeypatch)
    window = await _group_window(logged_in)
    async with session_scope() as db:
        for sid in ("a", "b"):
            db.add(Subject(id=sid, display_name="同名", trust_level="known"))
    ids = await _seed_unseen(window, [first, last], senders=["a" if who == "b" else "b", who])
    await publish_group_reply_delivery(logged_in, enabled=True)
    await worker.handle_attention_tick({})
    assert len(connector.sent) == router.decision_calls == 1
    other_window = await _group_window(logged_in, title="onebot:group:88889")
    other_ids = await _seed_unseen(other_window, [last], senders=[who])
    async with session_scope() as db:
        item = (await db.scalars(select(OutboxEvent).where(
            OutboxEvent.topic == "relationship.update", OutboxEvent.subject_id == who,
        ))).one()
        payload = dict(item.payload)
        target = await db.get_one(Message, ids[1])
        if change == "recall":
            target.recalled_at = utcnow()
        elif change == "hide":
            target.memory_hidden_at = utcnow()
        elif change == "other_window":
            payload.update(window_id=other_window, poll_target_message_id=other_ids[0])
        elif change == "other_message":
            payload["poll_target_message_id"] = other_ids[0]
        elif change == "recovery":
            target.recovery_record_only = True
        elif change == "other":
            payload["poll_target_message_id"] = ids[0]
        elif change == "legacy":
            payload.pop("poll_target_message_id", None)
            payload["user_text"] = "甲：其实我不是难过，只是累了\n乙：其实我不是难过，只是累了"
        item.payload = payload
    await worker.drain_outbox(only_topic="relationship.update", limit=10)
    async with session_scope() as db:
        events = list(await db.scalars(select(RelationshipEvent).where(
            RelationshipEvent.turn_id == payload["turn_id"],
        )))
    assert [(e.subject_id, e.kind, e.note) for e in events] == ([(who, "clarification", last)] if expect else [])
    if expect:
        assert f"message:{ids[1]}" in events[0].source_event_ids
        assert f"message:{ids[0]}" not in events[0].source_event_ids
        assert payload["user_text"] == last
