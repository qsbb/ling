"""The day page gets one current, owner-only line. No private timer data is a public contract."""
from __future__ import annotations

import pytest
from sqlalchemy import select

from ling.infra.db import session_scope
from ling.infra.models import AgendaObservationControlRow, AgendaObservationItemRow
from tests.integration.test_agenda_revisit import (
    KEEP,
    NOTE,
    _ask,
    _at,
    _breakfast,
    _record,
    _Reply,
    _saved,
    _scan,
)
from tests.integration.test_agenda_revisit import (
    enabled as enabled,
)
from tests.integration.test_daily_focus import (
    ACTOR,
    FOCUS,
    MON,
    _create_member,
    _item,
    _login,
    _member_client,
    _outline,
    _page,
    _request,
)
from tests.integration.test_timeline_rest import freeze

pytestmark = pytest.mark.w0_web


async def test_api_shows_only_current_owner_question_and_withdrawal_is_immediate(enabled, monkeypatch):
    freeze(monkeypatch, _at(600))
    await _create_member()
    async with session_scope() as db:
        db.add(AgendaObservationItemRow(actor_id=ACTOR, key="books", content={"text": "湖区的画册"}))
    await _outline(enabled, {**_ask(), "day_focus": FOCUS})
    saved = await _saved()
    owner = await _page(enabled.client)
    assert owner.get("revisit_note") == NOTE and owner["day_focus"] == FOCUS
    assert str(owner).count(NOTE) == 1
    assert all(word not in str(owner) for word in (saved["request_id"], saved["timing"], "湖区的画册", "after_eat"))
    async with _member_client(enabled) as client:
        await _login(client)
        member = await _page(client)
        assert not member.get("revisit_note") and NOTE not in str(member) and FOCUS not in str(member)
    async with session_scope() as db:
        (await db.scalar(select(AgendaObservationItemRow))).enabled = False
    removed = await _page(enabled.client)
    assert NOTE not in str(removed) and FOCUS not in str(removed)


async def test_manual_metadata_change_is_visible_without_new_activity_or_revision(enabled, monkeypatch):
    freeze(monkeypatch, _at(580))
    await _outline(enabled, KEEP)
    before = await _page(enabled.client)
    assert not before.get("revisit_note")
    router = _Reply(_ask(), {**KEEP, "revisit": None})
    assert await _scan(router, 581, manual=True) == "revisit_registered"
    current = await _page(enabled.client)
    assert current.get("revisit_note") == NOTE
    assert await _scan(router, 590, manual=True, job="remove") == "revisit_cancelled"
    final = await _page(enabled.client)
    assert not final.get("revisit_note")
    assert before["revision"] == current["revision"] == final["revision"]
    assert before["segments"] == current["segments"] == final["segments"]


async def test_later_question_does_not_expire_the_independent_original_focus(enabled, monkeypatch):
    freeze(monkeypatch, _at(530))
    await _outline(enabled, _request(_item(MON)))
    router = _Reply(_ask("keep"), {**KEEP, "revisit": None})
    assert await _scan(router, 561, manual=True) == "revisit_registered"
    active = await _page(enabled.client)
    assert active["day_focus"] == FOCUS and active["revisit_note"] == NOTE
    assert await _scan(router, 570, manual=True, job="remove") == "revisit_cancelled"
    after = await _page(enabled.client)
    assert after["day_focus"] == FOCUS and not after["revisit_note"]


@pytest.mark.parametrize("cause", ["pause", "consumed", "drink", "replace", "retract", "deferred"])
async def test_return_specific_focus_follows_verified_question_even_if_segments_did_not_change(enabled, monkeypatch, cause):
    freeze(monkeypatch, _at(510))
    payload = _breakfast() if cause == "drink" else _ask()
    focus = "等这一回有了结果，再看看要不要去湖边。"
    await _outline(enabled, {**payload, "day_focus": focus})
    before = await _page(enabled.client)
    assert before["day_focus"] == focus and before["revisit_note"] == NOTE
    if cause == "pause":
        async with session_scope() as db:
            db.add(AgendaObservationControlRow(actor_id=ACTOR, autonomous_paused=True, autonomous_epoch=1))
    elif cause == "consumed":
        router = _Reply(KEEP)
        assert await _scan(router) == "kept"
        assert router.material[0]["day_focus"] == focus
    elif cause == "drink":
        await _record(enabled, kind="drink")
    elif cause == "replace":
        assert await _scan(_Reply(_ask("keep", 750)), 586, manual=True) == "revisit_registered"
    elif cause == "retract":
        assert await _scan(_Reply({**KEEP, "revisit": None}), 587, manual=True) == "revisit_cancelled"
    else:
        bad = _Reply({}, {})
        assert await _scan(bad) == "invalid" and await _scan(bad, 641) == "invalid"
    freeze(monkeypatch, _at(650))
    after = await _page(enabled.client)
    assert after["revision"] == before["revision"] and focus not in str(after)
    assert after["revisit_note"] == (NOTE if cause == "replace" else None)


@pytest.mark.parametrize("reason", ["pause", "consumed", "drink", "deferred", "midnight"])
async def test_no_notice_when_no_longer_pending_or_runnable(enabled, monkeypatch, reason):
    freeze(monkeypatch, _at(510))
    await _outline(enabled, _breakfast() if reason == "drink" else _ask())
    assert (await _page(enabled.client)).get("revisit_note") == NOTE
    if reason == "pause":
        async with session_scope() as db:
            db.add(AgendaObservationControlRow(actor_id=ACTOR, autonomous_paused=True, autonomous_epoch=1))
    elif reason == "consumed":
        assert await _scan(_Reply(KEEP)) == "kept"
    elif reason == "drink":
        await _record(enabled, kind="drink")
    elif reason == "deferred":
        bad = _Reply({}, {})
        assert await _scan(bad) == "invalid"
        assert await _scan(bad, 641) == "invalid"
    freeze(monkeypatch, _at(1439 if reason == "midnight" else 650))
    if reason == "midnight":
        from datetime import timedelta

        freeze(monkeypatch, _at(1439) + timedelta(minutes=1))
    page = await _page(enabled.client)
    assert not page.get("revisit_note") and NOTE not in str(page)
