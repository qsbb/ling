"""A previous issue offers context only after an intentional, witnessed read."""

import json
from datetime import timedelta

import pytest
from sqlalchemy import select

from ling.infra.db import session_scope
from ling.infra.models import SelfExperienceRow, WorkEvent, WorkRow, utcnow
from ling.kernel.work import delivery
from tests.integration.test_work import command, get
from tests.integration.test_work_conditions import tick
from tests.integration.test_work_preservation import fact
from tests.integration.test_work_sources import correct
from tests.integration.test_work_terms import create, messages

ORIGINAL = "渡口篇，青色路牌下等着一只燕子"
NEXT = "沼泽篇，燕子从旧渡口飞来"
ALONE = "图册里画的是大风车"
DAY = timedelta(days=1)


async def series(e, *, deliver=False):
    start = utcnow()
    first = start + timedelta(seconds=1)
    win, wid = await create(
        e, "deliver" if deliver else "none", due=start.isoformat(), interval_days=1
    )
    key = await fact("swallow", "青色路牌")
    await tick(e, first, dict(action="search", text="swallow"))
    view = await tick(e, first, dict(action="write", text=ORIGINAL))
    assert "青色路牌" in str(view["上一步观察"])
    ref = (await get(e, wid))["latest"]
    await finish(e, wid, first, deliver)
    item = await get(e, wid)
    assert item["last_cycle"] == ref and not item["latest"]
    return win, wid, key, ref, first + DAY


async def finish(e, wid, now, deliver=False):
    await tick(e, now, dict(action="submit", ref=(await get(e, wid))["latest"], note="校过原文"))
    if deliver:
        assert await delivery.dispatch(e.settings, clock=lambda: now)


@pytest.mark.parametrize("operation", ["read", "check", "submit", "other"])
async def test_prior_head_is_optional_and_cannot_count_as_current(logged_in, operation):
    e = logged_in
    _, wid, _, ref, now = await series(e)
    action = dict(action=operation, ref=ref, note="确认")
    if operation == "other":
        action = dict(action="read", ref=ref + 1)
    if operation == "check":
        action.update(text="燕子")
    menu = await tick(e, now, action)
    assert menu["上期成品"] == {"ref": ref, "revision": 1}
    assert "青色路牌" not in str(menu) and not menu["已读回的最新稿"]
    status = await get(e, wid)
    assert status["revision"] == 2 and not status["latest"]
    events = await get(e, wid, "/events")
    attempts = [x for x in events if x["revision"] == 2 and x["activity"]]
    follow = await tick(e, now, dict(action="write", text=ALONE))
    observed = follow["上一步观察"]
    if operation == "read":
        assert observed == {"ref": ref, "body": ORIGINAL, "来源": "上期成品"}
        assert [x["kind"] for x in attempts] == ["read"]
        ids = [x["activity"] for x in events if x["kind"] in {"artifact", "read"}]
        assert len(set(ids)) == len(ids) == 2
        async with session_scope() as db:
            keys = await db.scalars(
                select(SelfExperienceRow.dedupe_key).where(
                    SelfExperienceRow.dedupe_key.in_(["activity:" + i for i in ids])
                )
            )
            assert sorted(keys) == sorted("activity:" + i for i in ids)
            assert ORIGINAL not in json.dumps(
                (await db.get(WorkRow, wid)).progress, ensure_ascii=False
            )
    else:
        assert "error" in observed and not attempts and "青色路牌" not in str(follow)
    await finish(e, wid, now)
    last = (await get(e, wid))["last_cycle"]
    assert last != ref and (await get(e, wid, f"/artifacts/{last}"))["body"] == ALONE
    await get(e, wid, f"/artifacts/{ref}", 404)
    await tick(e, now + DAY, dict(action="read", ref=ref))
    view = await tick(e, now + DAY, dict(action="read", ref=last))
    assert "error" in view["上一步观察"] and "青色路牌" not in str(view)
    assert view["上期成品"]["ref"] == last


@pytest.mark.parametrize("planned", [False, True])
@pytest.mark.parametrize("loss", ["intact", "origin", "activity", "read", "stamp", "unread"])
async def test_recover_only_the_current_drafts_independent_of_an_older_issue(
    logged_in, planned, loss
):
    e = logged_in
    _, wid, key, ref, now = await series(e)
    if planned:
        await tick(
            e,
            now,
            dict(
                action="plan", steps=[dict(name="image", task="图"), dict(name="text", task="文")]
            ),
        )
    await tick(e, now, dict(action="write", text=ALONE, step="image" if planned else None))
    keep = (await get(e, wid))["latest"]
    if loss != "unread":
        await tick(e, now, dict(action="read", ref=ref))
    follow = await tick(
        e, now, dict(action="write", text=NEXT, note="燕子稿", step="text" if planned else None)
    )
    assert (ORIGINAL in str(follow)) == (loss != "unread")
    last = (await get(e, wid))["latest"]
    assert keep != last and last
    if loss in ("origin", "unread"):
        await correct(key)
    elif loss != "intact":
        async with session_scope() as db:
            if loss == "activity":
                (await db.get(WorkEvent, (wid, ref))).activity_id = None
            else:
                ev = await db.scalar(
                    select(WorkEvent).where(WorkEvent.work_id == wid, WorkEvent.kind == "read")
                )
                if loss == "read":
                    ev.activity_id = None
                else:
                    ev.data = {**ev.data, "digest": "not-a-digest"}
    status = await get(e, wid)
    stale = loss not in ("intact", "unread")
    assert status["sources_changed"] == stale
    if stale:
        await get(e, wid, f"/artifacts/{last}", 404)
        await command(e, wid, "refresh")
    view = await tick(e, now, dict(action="ask", text="安排下一期？"))
    assert view["已读回的最新稿"]["ref"] == (keep if stale else last)
    assert (NEXT in str(view)) == (not stale)
    assert ("燕子稿" in str(view)) == (not stale)
    if stale or loss == "unread":
        assert not view.get("上期成品") and ORIGINAL not in str(view)
        await get(e, wid, f"/artifacts/{ref}", 404)
    if planned:
        assert set(view["已核验步骤"]) == ({"image"} if stale else {"image", "text"})


@pytest.mark.parametrize(
    "first_read,second_read,withdraw",
    [(True, True, True), (False, True, True), (True, False, True), (True, True, False)],
)
async def test_a_referenced_earlier_issue_is_checked_at_delivery(
    logged_in, first_read, second_read, withdraw
):
    e = logged_in
    win, wid, key, ref, now = await series(e, deliver=True)
    assert await messages(win) == [ORIGINAL]
    if first_read:
        await tick(e, now, dict(action="read", ref=ref))
    await tick(e, now, dict(action="write", text=NEXT))
    await finish(e, wid, now, True)
    current = (await get(e, wid))["last_cycle"]
    if second_read:
        await tick(e, now + DAY, dict(action="read", ref=current))
    view = await tick(e, now + DAY, dict(action="write", text="最后一篇，雪线"))
    assert NEXT in str(view) if second_read else NEXT not in str(view)
    await finish(e, wid, now + DAY)
    assert (await get(e, wid))["delivery"]["state"] == "queued"
    if withdraw:
        await correct(key)
    assert await delivery.dispatch(e.settings, clock=lambda: now + DAY)
    blocked = first_read and second_read and withdraw
    assert await messages(win) == [ORIGINAL, NEXT] + ([] if blocked else ["最后一篇，雪线"])
    item = await get(e, wid)
    assert (item["revision"] == 4) == (not blocked)
    if blocked:
        assert item["delivery"]["state"] != "delivered"


async def test_stale_read_does_not_copy_either_revision_from_an_earlier_issue(logged_in):
    e = logged_in
    _, wid, key, ref, now = await series(e)

    async def during_choice():
        await correct(key)
        return dict(action="read", ref=ref)

    before = await tick(e, now, during_choice)
    assert before["上期成品"]["ref"] == ref
    after = await tick(e, now, dict(action="write", text=ALONE))
    assert not after.get("上期成品") and ORIGINAL not in str(after) and "红站牌" not in str(after)
    assert not any(x["kind"] == "read" and x["activity"] for x in await get(e, wid, "/events"))


@pytest.mark.parametrize("confirmation", ["intact", "gone", "different"])
async def test_reopen_legacy_issue_using_its_original_confirmation(logged_in, confirmation):
    e = logged_in
    _, wid, key, ref, now = await series(e)
    async with session_scope() as db:
        w = await db.get(WorkRow, wid)
        cycle = w.progress["cycle"]
        # The earliest series kept only these two fields in the checkpoint.
        w.progress = {**w.progress, "cycle": {"knowledge": cycle["knowledge"], "ref": ref}}
        old = await db.get(WorkEvent, (wid, cycle["verification"]))
        old.data = {k: v for k, v in old.data.items() if k in ("ref", "digest", "assessment")}
        if confirmation == "gone":
            await db.delete(old)
        if confirmation == "different":
            old.data = {**old.data, "digest": "another-edition"}
    ok = confirmation == "intact"
    assert (await get(e, wid))["last_cycle"] == (ref if ok else None)
    await get(e, wid, f"/artifacts/{ref}", 200 if ok else 404)
    menu = await tick(e, now, dict(action="read", ref=ref))
    assert bool(menu.get("上期成品")) == ok
    view = await tick(e, now, dict(action="write", text=ALONE))
    assert (ORIGINAL in str(view)) == ok
    await correct(key)
    assert (await get(e, wid))["sources_changed"] == ok
