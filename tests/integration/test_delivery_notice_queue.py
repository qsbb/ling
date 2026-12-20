"""The receipt and its recognition candidate commit together, with work taking precedence."""

import json
from hashlib import sha256

import pytest
from sqlalchemy import select

from ling.domains.activity.service import ActivityService
from ling.domains.conversation.service import ConversationService, ReplyReceiptTarget
from ling.domains.intent.service import IntentService
from ling.domains.result_notices import mention
from ling.infra.db import session_scope
from ling.infra.models import Message, OutboxEvent, Turn, Window, WorkRow, utcnow

ACTIVITY = "activity.notice.recognize"
WORK = "work.notice.recognize"


def _digest(value):
    return sha256(json.dumps(value, ensure_ascii=False, separators=(",", ":")).encode()).hexdigest()


@pytest.mark.parametrize(("case", "topic"), [
    ("activity", ACTIVITY), ("work", WORK), ("ambiguous", None), ("revised", None),
    ("recalled", None), ("group", None),
])
async def test_one_private_delivery_has_at_most_one_recognition_target(logged_in, case, topic):
    actor, owner = logged_in.settings.actor_id, logged_in.subject_id
    async with session_scope() as db:
        window = Window(
            id="inbox", actor_id=actor, persona_id=logged_in.settings.persona_id, subject_id=owner,
            channel="onebot", connector_window_ref="demo:private:100200300",
            visibility="group_scope" if case == "group" else "subject_private",
        )
        db.add(window)
        await db.flush()
        db.add(Turn(id="turn", window_id=window.id, state="completed", client_turn_id="client", attempt=2))
        incoming = Message(
            id="in", window_id=window.id, turn_id="turn", role="user", sequence=1, text="写完告诉我",
            state="completed", origin="user_statement", attempt=2,
        )
        reply = Message(
            id="out", window_id=window.id, turn_id="turn", role="actor", sequence=2, text="写好就告诉你。",
            state="completed", origin="model_inference", attempt=2,
            recalled_at=utcnow() if case == "recalled" else None,
        )
        db.add_all([incoming, reply])
        await db.flush()
        intent = await IntentService(db, actor_id=actor).propose(
            kind="act", goal="另一件活动", source_kind="event", source_ref="notebook",
            window_id=window.id, subject_id=owner,
        )
        activity = await ActivityService(db, actor_id=actor).accept_intent(intent, now=utcnow())
        for number in range({"work": 1, "revised": 1, "ambiguous": 2}.get(case, 0)):
            work = WorkRow(
                id=f"work{number}", actor_id=actor, window_id=window.id, subject_id=owner,
                request_key=f"request{number}", fingerprint="fp", source={}, objective="写作",
                requirements="有回执", budget=1, delivery={"mode": "notify", "state": "pending"},
            )
            db.add(work)
            await db.flush()
            await mention(db, work, incoming)
            if case == "revised":
                work.revision += 1
        recipient = _digest([
            window.id, actor, owner, window.visibility, window.channel, window.origin_status,
            window.origin_scope, window.origin_instance_id, window.platform_reference,
        ])

    events = select(OutboxEvent).where(OutboxEvent.topic.in_((ACTIVITY, WORK)))
    target = ReplyReceiptTarget("inbox", "turn", 2, "out")
    with pytest.raises(RuntimeError, match="interrupted"):
        async with session_scope() as db:
            service = ConversationService(db, actor_id=actor)
            await service.confirm_reply_delivery(target)
            await db.flush()
            assert [event.topic for event in await db.scalars(events)] == ([topic] if topic else [])
            raise RuntimeError("interrupted")

    async with session_scope() as db:
        service = ConversationService(db, actor_id=actor)
        await service.confirm_reply_delivery(ReplyReceiptTarget("inbox", "turn", 1, "out"))
        assert (await db.get(Message, "out")).delivery_confirmed_at is None
        assert not (await db.scalars(events)).all()
        await service.confirm_reply_delivery(target)
        await service.confirm_reply_delivery(target)
    async with session_scope() as db:
        assert bool((await db.get(Message, "out")).delivery_confirmed_at) == (case != "recalled")
        rows = (await db.scalars(events)).all()
        assert [event.topic for event in rows] == ([topic] if topic else [])
        if topic == ACTIVITY:
            assert rows[0].payload == {
                "message_id": "out", "activity_ids": [activity.removeprefix("activity:")],
                "recipient": recipient,
            }
        if topic == WORK:
            assert rows[0].id == "promise_" + _digest(["out", "turn:2:work0:1"])[:48]
            assert rows[0].payload == {
                "work": "work0", "revision": 1, "message": "out", "original": "in",
                "target": recipient, "mode": "notify", "digest": _digest(reply.text),
            }
