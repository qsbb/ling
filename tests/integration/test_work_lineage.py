"""A long serial story keeps only its actual dependency chain and checks it in pages."""

from datetime import timedelta

import pytest
from sqlalchemy import event, select

from ling.domains.work import service
from ling.infra.db import session_scope
from ling.infra.models import WorkEvent, WorkRow
from ling.kernel.work import delivery
from tests.integration.test_work import configure, get
from tests.integration.test_work_conditions import tick
from tests.integration.test_work_cycle_read import ORIGINAL, series
from tests.integration.test_work_sources import correct
from tests.integration.test_work_terms import messages


async def count_queries(wid):
    async with session_scope() as db:
        row = await db.get(WorkRow, wid)
        connection = (await db.connection()).sync_connection
        count = 0

        def observe(*_):
            nonlocal count
            count += 1

        event.listen(connection, "before_cursor_execute", observe)
        try:
            assert await service.results_current(db, row)
        finally:
            event.remove(connection, "before_cursor_execute", observe)
        return count


async def check_first_witnesses(wid):
    # These all precede the most recent page. Check each loss in isolation.
    async with session_scope() as db:
        row = await db.get(WorkRow, wid)
        for kind in ("read", "artifact", "verified"):
            witness = await db.scalar(
                select(WorkEvent)
                .where(WorkEvent.work_id == wid, WorkEvent.kind == kind)
                .order_by(WorkEvent.seq)
                .limit(1)
            )
            activity, data = witness.activity_id, witness.data
            if kind == "verified":
                witness.data = {**data, "digest": "other-edition"}
            else:
                assert activity
                witness.activity_id = None
            await db.flush()
            assert not await service.results_current(db, row), kind
            witness.data, witness.activity_id = data, activity
            await db.flush()
            assert await service.results_current(db, row), kind


async def test_series_checks_even_the_first_source_in_batches(logged_in):
    e = logged_in
    days = 31
    await configure(e, budget=days * 3)
    win, wid, key, ref, now = await series(e, deliver=True)
    sent = [ORIGINAL]
    counts = {}
    for issue in range(2, days + 1):
        menu = await tick(e, now, dict(action="read", ref=ref))
        assert menu["上期成品"] == {"ref": ref, "revision": issue - 1}
        assert sent[-1] not in str(menu)
        body = f"燕子的日记（第{issue}期）"
        view = await tick(e, now, dict(action="write", text=body))
        assert view["上一步观察"]["body"] == sent[-1]
        if len(sent) > 1:
            assert sent[-2] not in str(view)
        async with session_scope() as db:
            ref = (await db.get(WorkRow, wid)).progress["latest"]
        await tick(e, now, dict(action="submit", ref=ref, note="已校对"))
        counts[issue] = await count_queries(wid)
        if issue == days:
            break
        assert await delivery.dispatch(e.settings, clock=lambda t=now: t)
        assert not await delivery.dispatch(e.settings, clock=lambda t=now: t)
        sent.append(body)
        now += timedelta(days=1)

    assert sorted(await messages(win)) == sorted(sent)
    assert (await get(e, wid, f"/artifacts/{ref}"))["body"] == body
    await check_first_witnesses(wid)
    await correct(key)
    await delivery.dispatch(e.settings, clock=lambda: now)
    assert sorted(await messages(win)) == sorted(sent)
    assert not (await get(e, wid))["latest"]
    await get(e, wid, f"/artifacts/{ref}", 404)
    # With 16 predecessors per query, the first page costs the same across
    # issues, and even the final two pages cannot require one call per issue.
    assert counts[2] > 0
    assert {counts[i] for i in range(2, 18)} == {counts[2]}, counts
    assert max(counts.values()) <= 2 * counts[2], counts


@pytest.mark.parametrize("abandoned", [0, 16])
async def test_separate_abandoned_reads_and_reject_conflicting_sources(logged_in, abandoned):
    e = logged_in
    _, wid, key, first_ref, now = await series(e)
    await tick(e, now, dict(action="read", ref=first_ref))
    await tick(e, now, dict(action="write", text="第二期，蜂鸟"))
    ref = (await get(e, wid))["latest"]
    await tick(e, now, dict(action="submit", ref=ref, note="已核对"))
    async with session_scope() as db:
        w = await db.get(WorkRow, wid)
        # An abandoned attempt in this work must neither grant a shortcut to a
        # stale draft nor act as an extra dependency, even across page breaks.
        for _ in range(abandoned):
            service.record(db, w, "read", {"previous": {}, "ref": first_ref})
    await tick(e, now + timedelta(days=1), dict(action="read", ref=ref))
    async with session_scope() as db:
        w = await db.get(WorkRow, wid)
        assert w.progress["prior_read"]
        assert await service.results_current(db, w)
        link = w.progress["prior_read"]
        read = await db.get(WorkEvent, (wid, link["seq"]))
        previous = {**read.data["previous"], "knowledge": {key: "outdated"}}
        read.data = {**read.data, "previous": previous}
        w.progress = {
            **w.progress,
            "cycle": previous,
            "prior_read": {**link, "digest": service.digest(read.data)},
        }
        await db.flush()
        assert not await service.results_current(db, w)
