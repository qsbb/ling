"""Scoped preference identity, replay, source-scoped corrections, and PostgreSQL invariants."""

from __future__ import annotations

import asyncio
from datetime import UTC, datetime, timedelta
from typing import Literal

import pytest
from sqlalchemy import select
from sqlalchemy.exc import IntegrityError

from ling.contracts.v1 import MemoryProposal, Origin, Visibility
from ling.domains.memory.service import MemoryService
from ling.infra.db import session_scope
from ling.infra.models import MemoryRow, Message, Window
from tests.integration.conftest import TestEnv

pytestmark = pytest.mark.w0_web


async def _record(
    logged_in: TestEnv, turn: str, value: str, *, slot: str = "likes",
    text: str | None = None, message: str | None = None, previous: str | None = None,
    timestamp: datetime | None = None,
    operation: Literal["assert", "change", "correct", "historical"] = "assert",
) -> str:
    async with session_scope() as session:
        result = await MemoryService(session).propose(
            MemoryProposal(
                proposal_id="pref-test",
                kind="assertion",
                text=text or f"用户喜欢 {value}",
                origin=Origin.user_statement,
                source_event_ids=[f"message:{message}" if message else f"turn:{turn}"],
                visibility=Visibility.subject_private,
                confidence=0.9,
            ),
            subject_id=logged_in.subject_id,
            source_window_id="pref-source-window" if message else None,
            source_message_id=message,
            previous_message_id=previous,
            occurred_at=timestamp,
            turn_id=turn,
            slot=slot,
            value=value,
            fact_operation=operation,
        )
        assert result is not None
        return result


async def _get(logged_in: TestEnv) -> list[MemoryRow]:
    async with session_scope() as session:
        return list(await session.scalars(select(MemoryRow).where(
            MemoryRow.subject_id == logged_in.subject_id,
        )))


async def test_concurrent_replay_keeps_two_likes_not_two_copies(logged_in: TestEnv) -> None:
    values = ["柚子茶", "桂花茶", " 柚子茶 ", "桂花茶", "柚子茶", "桂花茶"]
    ids = await asyncio.gather(*(
        _record(logged_in, "pref-same-turn", value, text=f"表述版本 {i}")
        for i, value in enumerate(values)
    ))
    assert ids[0] != ids[1]
    assert len(set(ids)) == 2
    rows = await _get(logged_in)
    assert {r.value: r.id for r in rows} == {"柚子茶": ids[0], "桂花茶": ids[1]}
    response = await logged_in.client.get("/v1/memory?view=library")
    assert response.status_code == 200, response.text
    assert set(ids) <= {row["memory_id"] for row in response.json()["memories"]}
    # Retraction leaves a tombstone in the replay key, not a new empty slot.
    async with session_scope() as session:
        assert await MemoryService(session).retract(ids[0], reason="test", subject_id=logged_in.subject_id)
    assert await _record(logged_in, "pref-same-turn", "柚子茶") == ids[0]
    assert {r.value for r in await _get(logged_in) if not r.retracted} == {"桂花茶"}


async def test_dislikes_multi_value_but_single_and_unlisted_slots_stay_unchanged(logged_in: TestEnv) -> None:
    for name in ("香菜", "生姜"):
        await _record(logged_in, "pref-dislike", name, slot="dislikes")
    assert len([r for r in await _get(logged_in) if r.slot == "dislikes"]) == 2

    old_id = await _record(logged_in, "pref-address", "杭州", slot="lives_in")
    assert await _record(logged_in, "pref-address", "苏州", slot="lives_in") == old_id
    old = next(r for r in await _get(logged_in) if r.id == old_id)
    assert old.value == "杭州"
    _ = await _record(logged_in, "pref-address-revision", "苏州", slot="lives_in", operation="change")
    rows = [r for r in await _get(logged_in) if r.slot == "lives_in"]
    assert {r.value for r in rows if r.valid_until is None} == {"苏州"}

    first_habit = await _record(logged_in, "pref-habit", "早起", slot="habit")
    assert await _record(logged_in, "pref-habit", "晚睡", slot="habit") == first_habit

    # The existing phase boundary and empty-slot idempotence still work.
    phase = await _record(logged_in, "pref-dislike", "香菜", slot="dislikes", operation="historical")
    assert phase != next(r.id for r in await _get(logged_in) if r.value == "香菜" and r.fact_phase == "current")
    raw = await _record(logged_in, "pref-legacy", "")
    assert await _record(logged_in, "pref-legacy", " ") == raw


async def test_database_also_rejects_raw_same_value_and_distinct_single_value(logged_in: TestEnv) -> None:
    for slot, left, right in (("likes", "柚子茶", " 柚子茶 "), ("lives_in", "杭州", "苏州")):
        _ = await _record(logged_in, f"pref-constraint-{slot}", left, slot=slot)
        async with session_scope() as session:
            with pytest.raises(IntegrityError):
                async with session.begin_nested():
                    session.add(MemoryRow(
                        id=f"pref-duplicate-{slot}", subject_id=logged_in.subject_id,
                        kind="assertion", text="raw duplicate", origin="user_statement",
                        visibility="subject_private", turn_id=f"pref-constraint-{slot}", slot=slot, value=right,
                    ))
                    await session.flush()


async def _messages(logged_in: TestEnv, correction: str) -> tuple[datetime, datetime]:
    old_at = datetime(2026, 12, 1, 1, tzinfo=UTC)
    new_at = old_at + timedelta(minutes=1)
    async with session_scope() as session:
        session.add(Window(
            id="pref-source-window", actor_id=logged_in.settings.actor_id,
            persona_id=logged_in.settings.persona_id, subject_id=logged_in.subject_id,
        ))
        await session.flush()
        session.add_all([
            Message(
                id="pref-old-message", window_id="pref-source-window", role="user",
                sender_subject_id=logged_in.subject_id, sequence=1, created_at=old_at,
                text="我喜欢柚子茶，也喜欢桂花茶。",
            ),
            Message(
                id="pref-new-message", window_id="pref-source-window", role="user",
                sender_subject_id=logged_in.subject_id, sequence=2, created_at=new_at, text=correction,
            ),
        ])
        await session.flush()
        _ = await MemoryService(session).record_episode(
            subject_id=logged_in.subject_id, window_id="pref-source-window", turn_id="pref-new",
            summary=correction, source_event_ids=["message:pref-new-message"],
            source_message_id="pref-new-message", previous_message_id="pref-old-message", occurred_at=new_at,
        )
    return old_at, new_at


@pytest.mark.parametrize("out_of_order", [False, True])
async def test_grounded_correction_changes_only_named_value_in_either_order(
    logged_in: TestEnv, out_of_order: bool,
) -> None:
    old_at, new_at = await _messages(logged_in, "刚才柚子茶说错了，我喜欢的是红茶。")

    async def original():
        for name in ("柚子茶", "桂花茶"):
            await _record(logged_in, "pref-old", name, message="pref-old-message", timestamp=old_at)

    async def correction():
        await _record(
            logged_in, "pref-new", "红茶", message="pref-new-message", previous="pref-old-message",
            timestamp=new_at, operation="correct",
        )

    if out_of_order:
        await correction()
        await original()
    else:
        await original()
        await correction()
    await original()
    await correction()
    rows = {r.value: r for r in await _get(logged_in)}
    assert set(rows) == {"柚子茶", "桂花茶", "红茶"}
    assert rows["柚子茶"].retracted
    assert rows["柚子茶"].superseded_by == rows["红茶"].id
    assert rows["红茶"].supersedes == rows["柚子茶"].id
    assert not rows["桂花茶"].retracted and rows["桂花茶"].valid_until is None


async def test_ambiguous_automatic_correction_does_not_cancel_siblings_but_web_id_can(
    logged_in: TestEnv,
) -> None:
    old_at, new_at = await _messages(logged_in, "刚才说错了，我喜欢的是红茶。")
    first, second = [await _record(logged_in, "pref-old", name, message="pref-old-message", timestamp=old_at)
                     for name in ("柚子茶", "桂花茶")]
    await _record(
        logged_in, "pref-new", "红茶", message="pref-new-message", previous="pref-old-message",
        timestamp=new_at, operation="correct",
    )
    assert all(not r.retracted for r in await _get(logged_in))
    response = await logged_in.client.post(
        f"/v1/memory/{first}/supersede", json={"text": "用户喜欢 拿铁", "reason": "只纠正柚子茶"},
    )
    assert response.status_code == 200, response.text
    rows = {r.id: r for r in await _get(logged_in)}
    assert rows[first].retracted
    assert not rows[second].retracted
    assert sum(r.supersedes == first and not r.retracted for r in rows.values()) == 1
