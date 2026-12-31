"""Admission and actual acknowledgements must agree across independent DB sessions."""

import asyncio

from sqlalchemy import update

from ling.infra.db import session_scope
from ling.infra.group_budget import participation_counts, reserve_turn, settle_turn
from ling.infra.models import Message, Window, utcnow
from tests.integration.test_attention_polling import _group_window


async def test_last_slot_serializes_and_unknown_is_not_confirmed(logged_in):
    window = await _group_window(logged_in)

    async def compete(turn):
        async with session_scope() as session:
            return await reserve_turn(session, window, turn, limit=1)

    claimed = await asyncio.gather(compete("ta"), compete("tb"))
    assert sum(claimed) == 1
    winner = ("ta", "tb")[claimed.index(True)]
    async with session_scope() as session:
        await settle_turn(session, window, winner, confirmed=0, uncertain=True)
        stats = await participation_counts(session, window)
        assert (stats.turns, stats.parts, stats.pending) == (0, 0, 1)
    assert not await compete("tc")
    async with session_scope() as session:
        await settle_turn(session, window, winner, confirmed=0, uncertain=False)
    assert await compete("tc")
    async with session_scope() as session:
        await settle_turn(session, window, "tc", confirmed=1, uncertain=False)
        await settle_turn(session, window, "tc", confirmed=3, uncertain=False)
        await settle_turn(session, window, "tc", confirmed=1, uncertain=False)
        assert await reserve_turn(session, window, "td", limit=1, exempt=True)
        assert not await reserve_turn(session, window, "td", limit=1, exempt=True)
        await settle_turn(session, window, "td", confirmed=1, uncertain=False)
        result = await participation_counts(session, window)
        assert (result.turns, result.parts, result.pending) == (2, 4, 0)


async def test_platform_draft_is_not_a_confirmed_group_turn(logged_in):
    window = await _group_window(logged_in)
    async with session_scope() as session:
        await session.execute(update(Window).where(Window.id == window).values(channel="onebot", origin_status="unknown"))
        message = Message(id="draft", window_id=window, role="actor", text="还没发", sequence=1, turn_id="ta")
        session.add(message)
        await session.flush()
        assert (await participation_counts(session, window)).turns == 0
        message.delivery_confirmed_at = utcnow()
        await session.flush()
        assert (await participation_counts(session, window)).turns == 1


async def test_browse_renews_only_its_own_claim_for_another_request(logged_in):
    from datetime import timedelta
    from types import SimpleNamespace

    from ling.infra.models import AttentionCursorRow
    from ling.kernel.qq_browse import QQBrowse
    from ling.ports.config import EffectiveConfig, RequestPolicy

    window = await _group_window(logged_in)
    now = utcnow()
    claim = now + timedelta(seconds=70)
    config = EffectiveConfig(revision=3, request_policy=RequestPolicy(timeout_seconds=180))
    view = SimpleNamespace(window_id=window, poll_claim=claim, config=config)
    async with session_scope() as db:
        db.add(AttentionCursorRow(window_id=window, next_due_at=now, lease_until=claim))
    async with session_scope() as db:
        assert await QQBrowse.renew_poll_claim(view, db, "dialogue.fast", now=now)
        assert view.poll_claim == now + timedelta(seconds=210)
    newer = now + timedelta(seconds=240)
    async with session_scope() as db:
        row = await db.get(AttentionCursorRow, window)
        assert row.lease_until == view.poll_claim
        row.lease_until = newer
    async with session_scope() as db:
        assert not await QQBrowse.renew_poll_claim(view, db, "dialogue.fast", now=now + timedelta(seconds=50))
        assert (await db.get(AttentionCursorRow, window)).lease_until == newer
        view.poll_claim = newer
        assert not await QQBrowse.renew_poll_claim(view, db, "dialogue.fast", now=newer)


async def test_native_read_owns_only_its_admitted_intersection(logged_in):
    from datetime import timedelta
    from types import SimpleNamespace

    from ling.infra.models import AttentionCursorRow, PhoneStateRow
    from ling.kernel.qq_browse import QQBrowse
    from tests.integration.test_attention_polling import _seed_unseen

    window = await _group_window(logged_in)
    first, second, third, last = await _seed_unseen(window, ["老话题", "没看到", "新的独立问题", "正在直入"])
    now = utcnow()
    claim = now + timedelta(minutes=1)
    async with session_scope() as session:
        session.add(AttentionCursorRow(window_id=window, next_due_at=now, lease_until=claim))
        await session.execute(update(Message).where(Message.id == last).values(turn_id="live"))
    view = SimpleNamespace(
        window_id=window, actor_id=logged_in.settings.actor_id,
        native_tools=True, _last_page_size=3,
        viewport=SimpleNamespace(seen_message_ids={first, third, last}),
        poll_sources=(first, second, last), poll_target=first, poll_claim=now, mention_ids=(),
    )
    async with session_scope() as session:
        assert not await QQBrowse.claim_group_read(view, session, "old")
        assert (await session.get(Message, first)).attention_state == "unseen"
        assert await session.get(PhoneStateRow, view.actor_id) is None
        view.poll_claim = claim
        assert await QQBrowse.claim_group_read(view, session, "new")
        assert view._read_group_ids == [first]
    async with session_scope() as session:
        assert (await session.get(AttentionCursorRow, window)).lease_until is None
        assert (await session.get_one(PhoneStateRow, view.actor_id)).last_result == "查看了 3 条 QQ 消息"
        assert (await session.get(Message, first)).attention_state == "seen"
        for other in [second, third, last]:
            assert (await session.get(Message, other)).attention_state == "unseen"
        assert (await session.get(Message, second)).seen_at is None
        assert (await session.get(Message, third)).seen_at is not None
        assert (await session.get(Message, last)).seen_at is not None
        view.poll_claim, view.poll_sources, view.poll_target = None, (), None
        assert await QQBrowse.claim_group_read(view, session, "live")
        assert view._read_group_ids == [last]


async def test_poll_log_distinguishes_waiting_from_generation_failure(logged_in):
    from ling.domains.attention.service import GroupAttentionScheduler
    from ling.infra.models import AttentionPollLogRow
    from tests.integration.test_attention_polling import _seed_unseen

    window = await _group_window(logged_in)
    old, target = await _seed_unseen(window, ["还没翻到", "结果明天再说"])
    async with session_scope() as db:
        scheduler = GroupAttentionScheduler(db, actor_id=logged_in.settings.actor_id)
        await scheduler.ensure_cursor(window)
        assert window in await scheduler.due_windows()
        result = await scheduler.poll_window(window, chooser=None, browse_current=True)
        assert result.decision == "browse" and result.target_message_id == target
        result = await scheduler.finish_browse(
            result, read_ids=(target,), action="wait", delivered=False,
            status="model_silence", reason="group_wait",
        )
        assert result.diagnostic_candidates == (target,)
        assert result.observation() == {
            "read": "looked", "read_count": 1, "action": "wait", "delivery": "not_attempted",
        }
    async with session_scope() as db:
        row = await db.get(AttentionPollLogRow, result.poll_log_id)
        assert (row.decision, row.reason, row.llm_calls) == ("ignored", "group_wait", 1)
        assert (await db.get(Message, target)).handled_as == "ignored"
        assert (await db.get(Message, old)).handled_as is None


async def test_unlimited_and_custom_period_use_the_same_reservations(logged_in):
    from datetime import timedelta

    from ling.infra.models import IdempotencyKey
    from ling.ports.config import DialoguePolicy

    window = await _group_window(logged_in)
    limit = DialoguePolicy().group_turn_budget
    assert limit == "unlimited"
    async with session_scope() as session:
        for i in range(6):
            assert await reserve_turn(session, window, str(i), limit=limit)
            await settle_turn(session, window, str(i), confirmed=2, uncertain=False)
        assert not await reserve_turn(session, window, "one", limit={"minutes": 10, "turns": 6})
        await session.execute(update(IdempotencyKey).where(
            IdempotencyKey.key.startswith(window + ":")
        ).values(created_at=utcnow() - timedelta(minutes=7)))
        await session.commit()
        assert not await reserve_turn(session, window, "two", limit={"minutes": 10, "turns": 6})
        assert await reserve_turn(session, window, "three", limit={"minutes": 10, "turns": 7})
        assert await reserve_turn(session, window, "four", limit={"minutes": 6, "turns": 6})
        assert not await reserve_turn(session, window, "five", limit=2)
        assert await reserve_turn(session, window, "five", limit="unlimited")
        assert not await reserve_turn(session, window, "five", limit="unlimited")
