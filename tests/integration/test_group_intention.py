"""Short-term group decisions, using PostgreSQL and a signed synthetic OneBot ingress."""

from __future__ import annotations

import asyncio
import json
from datetime import timedelta
from unittest.mock import AsyncMock

import pytest
import pytest_asyncio

from ling import worker
from ling.domains.attention.participation import (
    expire_intentions,
    has_intention,
    load_intention,
    save_intention,
)
from ling.domains.attention.service import GroupAttentionScheduler
from ling.infra.db import session_scope
from ling.infra.models import (
    AttentionCursorRow,
    ConnectorInstance,
    GroupIntentionRow,
    Message,
    SessionPolicyRow,
    Subject,
    Window,
    WindowDialogueOverride,
    utcnow,
)
from tests.integration.test_attention_polling import _seed_unseen
from tests.integration.test_phone_attention import _enqueue, _prepare
from tests.integration.test_tools_turn_wiring import endpoint as endpoint  # noqa: F401

pytestmark = pytest.mark.w0_web
NOTE = {"operation": "replace", "scope": "topic", "note": "他们还打算试哪种散热片？"}


@pytest_asyncio.fixture
async def room(logged_in):
    async with session_scope() as db:
        db.add(ConnectorInstance(scope="onebot", instance_id="intent", display_name="测试实例"))
        await db.flush()
        group = Window(
            id="window-test", actor_id=logged_in.settings.actor_id, subject_id=logged_in.subject_id,
            persona_id=logged_in.settings.persona_id, connector_window_ref="intent:group:100200300",
            origin_status="known", origin_scope="onebot", origin_instance_id="intent",
            platform_account_ref="100200301", channel="onebot", visibility="group_scope",
        )
        db.add(group)
        await db.flush()
        for index, mid in enumerate(("a", "b", "c")):
            db.add(Message(
                id=mid, window_id=group.id, sender_subject_id=logged_in.subject_id, role="user",
                sequence=index + 1, text=mid, attention_state="seen", seen_at=utcnow(),
            ))
    return group


async def _allowed(mid):
    return mid in {"a", "b", "c"}


async def _remember(db, room, now, *, ids=("a",), expires_at=None):
    before = await load_intention(db, room, now=now, authorized=_allowed)
    assert before.available and not before.note
    assert await save_intention(
        db, room, expected=before, intention=NOTE, source_ids=ids, decision_id="choice",
        now=now, expires_at=expires_at,
    )
    after = await load_intention(db, room, now=now, authorized=_allowed)
    assert after.note == NOTE["note"] and after.version > before.version
    assert after.source_ids == ids and after.created_at == now
    assert NOTE["note"] not in repr(after)
    return after


async def test_revision_survives_reopen_and_never_turns_optional_bad_field_into_a_command(room):
    now = utcnow()
    async with session_scope() as db:
        prior = await _remember(db, room, now)
    later = now + timedelta(seconds=5)
    async with session_scope() as db:
        assert await load_intention(db, room, now=later, authorized=_allowed) == prior
        for bad in (None, True, {"operation": "clear", "note": "invalid"}, {**NOTE, "note": ["x"]},
                    {**NOTE, "note": "x" * 161}, {**NOTE, "scope": []}, {**NOTE, "note": "a\nb"}):
            assert await save_intention(db, room, expected=prior, intention=bad, source_ids=["b"], now=later)
        assert await load_intention(db, room, now=later, authorized=_allowed) == prior
        assert await save_intention(
            db, room, expected=prior, intention={**NOTE, "scope": "window", "note": "听听就行"},
            source_ids=["b"], now=later,
        )
        changed = await load_intention(db, room, now=later, authorized=_allowed)
        assert changed.note == "听听就行" and changed.scope == "window" and changed.created_at == later
        assert changed.source_ids == ("a", "b")
        assert not await save_intention(
            db, room, expected=prior, intention={"operation": "clear"}, source_ids=["a"], now=later,
        )
        assert await save_intention(
            db, room, expected=changed, intention={"operation": "clear"}, source_ids=(), now=later,
        )
        empty = await load_intention(db, room, now=later, authorized=_allowed)
        assert empty.available and not empty.note and empty.version > changed.version
        assert not await save_intention(
            db, room, expected=changed, intention=NOTE, source_ids=["c"], now=later,
        )


async def test_expiry_obeys_existing_focus_and_clears_without_opening_a_group(room):
    now = utcnow()
    end = now + timedelta(seconds=7)
    async with session_scope() as db:
        db.add(AttentionCursorRow(window_id=room.id, next_due_at=end, focused_until=end))
        prior = await _remember(db, room, now, expires_at=now + timedelta(hours=1))
        assert prior.expires_at == end
        assert await load_intention(db, room, now=end - timedelta(microseconds=1), authorized=_allowed) == prior
        assert (await load_intention(db, room, now=end, authorized=_allowed)).note is None
        assert not await save_intention(db, room, expected=prior, intention=NOTE, source_ids=["a"], now=end)
        await expire_intentions(db, now=end)
        row = await db.get(GroupIntentionRow, room.id, populate_existing=True)
        assert row.version > prior.version and row.scope is row.note is row.source_ids is row.source_proof is None


@pytest.mark.parametrize("change", ["retraction", "generation", "policy", "archive", "receiver", "persona", "access"])
async def test_every_original_is_required_for_the_note_and_the_phone_hint(room, change):
    now = utcnow()
    async with session_scope() as db:
        prior = await _remember(db, room, now, ids=("a", "b"))
        assert await has_intention(db, room, authorized=_allowed, now=now, persona_id=room.persona_id)
        assert not await has_intention(db, room, authorized=_allowed, now=now, persona_id="other")
        assert not (await load_intention(db, room, now=now)).available
        (await db.get(Message, "c")).memory_hidden_at = now
        assert await load_intention(db, room, authorized=_allowed, now=now) == prior
        if change == "retraction":
            (await db.get(Message, "a")).retracted_at = now
        elif change == "generation":
            (await db.get(Subject, room.subject_id)).forget_generation += 1
        elif change == "policy":
            db.add(SessionPolicyRow(subject_id=room.subject_id, mode="sealed"))
        elif change == "archive":
            (await db.get(Window, room.id)).archived = True
        elif change == "receiver":
            (await db.get(Window, room.id)).platform_account_ref = "100200302"
        elif change == "persona":
            db.add(WindowDialogueOverride(
                window_id=room.id, updated_by="tester", overrides={"persona_id": "another"},
            ))
        else:
            async def revoke(mid):
                return mid != "a"

            prior = await load_intention(db, room, now=now, authorized=_allowed)
        auth = revoke if change == "access" else _allowed
        assert not (await load_intention(db, room, authorized=auth, now=now)).note
        assert not await has_intention(db, room, authorized=auth, now=now, persona_id=room.persona_id)
        if change != "access":
            assert not await save_intention(
                db, room, expected=prior, intention=NOTE, source_ids=["c"], now=now,
            )


async def test_concurrent_initial_and_later_updates_do_not_overwrite_a_newer_decision(room):
    async def competition(prior):
        async def replace(mid):
            async with session_scope() as db:
                return await save_intention(
                    db, room, expected=prior, intention={**NOTE, "note": mid}, source_ids=[mid],
                )

        outcomes = await asyncio.gather(replace("a"), replace("b"))
        assert sorted(outcomes) == [False, True]
        async with session_scope() as db:
            winner = await load_intention(db, room, authorized=_allowed)
            assert winner.note == ("a" if outcomes[0] else "b")
            return winner

    async with session_scope() as db:
        start = await load_intention(db, room, authorized=_allowed)
    first = await competition(start)
    assert (await competition(first)).version == first.version + 1


async def test_phone_choice_sees_only_a_boolean_for_the_right_group_and_can_leave(
    logged_in, monkeypatch, endpoint,
):
    fake = await _prepare(logged_in, monkeypatch)
    first, first_window = await _enqueue(logged_in)
    second, second_window = await _enqueue(logged_in, 1)
    now = utcnow()
    async with session_scope() as db:
        window = await db.get(Window, second_window)
        source = await db.get(Message, second)
        source.attention_state = "seen"
        source.seen_at = now
        expected = await load_intention(db, window, authorized=AsyncMock(return_value=True))
        assert await save_intention(db, window, expected=expected, intention=NOTE, source_ids=[second])
        scheduler = GroupAttentionScheduler(db, actor_id=logged_in.settings.actor_id)
        for wid, age in ((first_window, 2), (second_window, 1)):
            (await scheduler.ensure_cursor(wid)).next_due_at = now - timedelta(minutes=age)
    fresh, = await _seed_unseen(second_window, ["第二个群也有通知"], start_seq=50, senders=[logged_in.subject_id])
    endpoint.script.append(({"content": '{"action":"leave"}'}, "stop"))
    await worker.handle_attention_tick({})
    assert len(endpoint.requests) == 1
    info = json.loads(endpoint.requests[0]["messages"][1]["content"])
    assert [item["还有自己的打算"] for item in info["群通知"]] == [False, True]
    assert [item["未读条数"] for item in info["群通知"]] == [1, 1]
    assert all(key not in str(info) for key in (
        NOTE["note"], "仅供本群", "第二个群也有通知", first, first_window, second, second_window,
    ))
    assert not any("send_" in item["action"] for item in fake.sent)
    async with session_scope() as db:
        assert (await db.get(Message, first)).attention_state == "unseen"
        assert (await db.get(Message, fresh)).attention_state == "unseen"


@pytest.mark.parametrize("scope", ["topic", "window"])
async def test_leave_expires_only_the_current_visit_note_without_renewing_a_topic(room, scope):
    from ling.kernel.group_participation import GroupView, apply_choice

    async with session_scope() as db:
        prior = await load_intention(db, room, authorized=_allowed)
        assert await apply_choice(db, room, GroupView(prior, ""), action="listen",
                                  intention={**NOTE, "scope": scope}, sources=["a"])
        active = await load_intention(db, room, authorized=_allowed)
        assert active.note == NOTE["note"]
        assert await apply_choice(db, room, GroupView(active, ""), action="leave", intention=None, sources=["b"])
        current = await load_intention(db, room, authorized=_allowed)
        if scope == "window":
            assert not current.note and current.version > active.version
        else:
            assert current == active
