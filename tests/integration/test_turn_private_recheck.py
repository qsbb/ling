"""An unconfirmed queue item must never turn into a second send or a Web draft."""

from __future__ import annotations

import asyncio
import copy
import json
import pickle
from datetime import timedelta

import pytest
from sqlalchemy import select

from ling.api.routes.chat import _sse
from ling.domains.conversation.service import ConversationService
from ling.infra import db
from ling.infra.models import ActorEvent, Message, Subject, Turn, Window, utcnow
from ling.kernel import turn_settlement
from ling.kernel.turn import CancelRegistry, StagedReply, TurnCoordinator, TurnStreamEvent
from ling.ports.model import ModelChunk
from tests.integration.conftest import read_sse
from tests.integration.test_stop_signal_scope import _slow_config
from tests.integration.test_turn_settlement import _fault
from tests.regression.chat_fixture import ScriptedProvider, install_provider

PRIVATE_TEXT = "这条草稿只能交给原队列。"


async def _pending(env, monkeypatch, *, staged=True, channel="onebot", suppressed=False):
    async with db.session_scope() as session:
        service = ConversationService(session, actor_id=env.settings.actor_id, persona_id=env.settings.persona_id)
        window = await service.create_window(subject_id=env.subject_id, channel=channel)
        turn = await service.create_turn(window.id, client_turn_id="private", config_revision=1)
        source = await service.add_message(
            window.id, role="user", text="你好", turn_id=turn.id, sender_subject_id=env.subject_id,
        )

    async def script(_request):
        yield ModelChunk(delta=PRIVATE_TEXT)
        yield ModelChunk(done=True, finish_reason="stop")

    provider = ScriptedProvider(script)
    coordinator = TurnCoordinator(
        router=install_provider(env, provider), actor_id=env.settings.actor_id, settings=env.settings,
        cancels=CancelRegistry(), persona_id=env.settings.persona_id, stage_reply_for_delivery=staged,
        allow_self_recall=False,
    )
    with monkeypatch.context() as patch:
        hits = _fault(patch, "unknown")
        finalize = coordinator._finalize
        candidates = []

        async def capture(**kwargs):
            if suppressed:
                kwargs["floor_held"] = False
            await finalize(**kwargs)
            candidates.append(kwargs["settlement"].result)

        patch.setattr(coordinator, "_finalize", capture)
        queue = await coordinator.run_turn(
            window_id=window.id, subject_id=env.subject_id, turn_id=turn.id,
            user_text="你好", config=_slow_config(),
        )
        frames = []
        async with asyncio.timeout(10):
            while (item := await queue.get()) is not None:
                frames.append(item)
    assert hits == ["unknown"] and len(provider.requests) == 1
    checking = frames[-1]
    assert checking.event == "turn.checking" and checking.data["attempt"] == 1
    async with db.independent_session_scope() as reader:
        event = (await reader.scalars(select(ActorEvent).where(ActorEvent.causation_id == turn.id))).one()
        reply = await reader.scalar(select(Message).where(Message.turn_id == turn.id, Message.role == "actor"))
        assert event.type == "turn.completed" and event.payload["attempt"] == 1
        assert event.payload["suppressed"] is suppressed
        assert event.payload["staged"] is (staged and not suppressed)
        assert "message_id" in event.payload and event.payload["message_id"] == (reply.id if reply else None)
        assert (reply is None) is staged
    assert PRIVATE_TEXT not in json.dumps(event.payload, ensure_ascii=False)
    assert PRIVATE_TEXT not in repr(checking)
    assert PRIVATE_TEXT not in _sse(checking.event, checking.data).decode()
    return checking, event, source.message_id, candidates[0]


@pytest.mark.parametrize("staged", [False, True])
async def test_private_recheck_returns_the_original_once_after_commit(logged_in, monkeypatch, staged, caplog):
    item, event, _, original = await _pending(logged_in, monkeypatch, staged=staged)
    clone = TurnStreamEvent(item.event, dict(item.data))
    assert await turn_settlement.recheck_private_result(clone) is None
    with pytest.raises((AttributeError, TypeError)):
        pickle.dumps(item)
    results = await asyncio.gather(*(
        turn_settlement.recheck_private_result(frame) for frame in (item, item, copy.copy(item))
    ))
    result, = [r for r in results if r is not None]
    assert result is original
    assert result.event == "turn.completed"
    assert result.data["turn_id"] == event.causation_id and result.data["attempt"] == 1
    if staged:
        draft = result.data["staged_reply"]
        assert isinstance(draft, StagedReply) and draft.text == PRIVATE_TEXT
        assert result.data.get("message") is None
        assert PRIVATE_TEXT not in repr(draft)
        resume = await logged_in.client.get(f"/v1/turns/{event.causation_id}/resume?attempt=1")
        assert resume.status_code == 200 and PRIVATE_TEXT not in resume.text
        assert [name for name, _ in await read_sse(resume)] == ["turn.resumed", "turn.finished"]
        history = await logged_in.client.get(f"/v1/sessions/{event.window_id}/messages")
        assert history.status_code == 200 and PRIVATE_TEXT not in history.text
    else:
        assert result.data["message"]["text"] == PRIVATE_TEXT
        assert result.data["message"]["message_id"] == event.payload["message_id"]
    assert PRIVATE_TEXT not in repr(result) and PRIVATE_TEXT not in caplog.text
    assert await turn_settlement.recheck_private_result(item) is None


@pytest.mark.parametrize("change", [
    "web", "suppressed", "missing", "actor", "window", "attempt", "replaced", "stopped",
    "expired", "archived", "source", "recalled", "generation", "wrong_message", "unavailable",
    "event_id", "missing_staged", "missing_message", "confirmed", "saved_suppressed", "wrong_staged",
])
async def test_private_recheck_refuses_stale_or_unproven_candidates(logged_in, monkeypatch, change):
    item, saved, source, _ = await _pending(
        logged_in, monkeypatch,
        staged=change not in {"web", "recalled", "wrong_message", "confirmed", "saved_suppressed", "missing_staged"},
        channel="web" if change == "web" else "onebot", suppressed=change in {"suppressed", "saved_suppressed"},
    )
    async with db.session_scope() as session:
        event = await session.get(ActorEvent, saved.id)
        if change == "missing":
            event.payload = {k: v for k, v in event.payload.items() if k != "suppressed"}
        elif change == "missing_staged":
            event.payload = {k: v for k, v in event.payload.items() if k != "staged"}
        elif change == "missing_message":
            event.payload = {k: v for k, v in event.payload.items() if k != "message_id"}
        elif change == "wrong_staged":
            event.payload = {**event.payload, "staged": False}
        elif change == "confirmed":
            (await session.get(Message, event.payload["message_id"])).delivery_confirmed_at = utcnow()
        elif change == "event_id":
            event.id = "similar-but-different-event"
        elif change == "actor":
            event.actor_id = "another"
        elif change == "window":
            event.window_id = "another"
        elif change == "attempt":
            event.payload = {**event.payload, "attempt": 2}
        elif change == "replaced":
            (await session.get(Turn, event.causation_id)).attempt = 2
        elif change == "stopped":
            (await session.get(Turn, event.causation_id)).state = "stopped"
        elif change == "expired":
            event.valid_until = utcnow() - timedelta(seconds=1)
        elif change == "archived":
            (await session.get(Window, event.window_id)).archived = True
        elif change == "source":
            (await session.get(Message, source)).retracted_at = utcnow()
        elif change == "recalled":
            (await session.get(Message, event.payload["message_id"])).recalled_at = utcnow()
        elif change == "generation":
            (await session.get(Subject, logged_in.subject_id)).forget_generation += 1
        elif change == "wrong_message":
            event.payload = {**event.payload, "message_id": source}
    if change == "unavailable":
        def unavailable():
            raise ConnectionError("check failed")

        monkeypatch.setattr(db, "independent_session_scope", unavailable)
    assert await turn_settlement.recheck_private_result(item) is None
