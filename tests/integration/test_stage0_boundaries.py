"""回执、重启、空时钟与原会话路由的正反对照。"""

import asyncio
import os
import sys
from datetime import UTC, datetime, timedelta
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from ling import worker
from ling.api.routes import desktop
from ling.infra.db import session_scope
from ling.kernel.independent_activity import CONSIDER
from ling.models.router import StreamOutcome
from ling.ports.model import ModelChunk
from tests.integration.test_activity_boundaries import _at, _seed_day
from tests.integration.test_desktop_tasks import NOTE, PATH, _claim, _queue, _report
from tests.integration.test_desktop_tasks import linked as linked
from tests.integration.test_proactive_dispatch import _candidate, _settlement, _window
from tests.integration.test_work import Model

pytestmark = pytest.mark.w0_web


async def test_timeout_and_verified_through_same_report(linked, monkeypatch):
    owner, companion = linked
    clock = datetime.now(UTC)
    monkeypatch.setattr(desktop, "utcnow", lambda: clock)
    result = {}
    for mode in ("timeout", "verified"):
        if mode == "verified":
            await companion.post(PATH + "/companion/poll", json={"ready": True})
            assert (await owner.put(PATH + "/control", json={"paused": False})).status_code == 200
        await _queue(owner)
        task = await _claim(companion)
        assert task
        for step in ("opened", "written"):
            assert await _report(companion, task, step)
        if mode == "timeout":
            clock += timedelta(seconds=desktop.LEASE_SECONDS + 1)
        accepted = await _report(companion, task, "verified", readback=NOTE)
        assert accepted is (mode == "verified")
        assert not await _report(companion, task, "verified", readback=NOTE)
        items = (await owner.get(PATH)).json()["tasks"]
        matching = [x for x in items if x["id"] == task["id"]]
        assert len(matching) == 1
        result[mode] = matching[0]["state"]
    print("two report outcomes", result)
    assert result == {"timeout": "interrupted", "verified": "succeeded"}


async def test_only_one_actual_call_at_the_new_information_boundary(logged_in, monkeypatch):
    clock = _at(599)
    monkeypatch.setattr(worker, "utcnow", lambda: clock)
    # The outbox claim and its authorization check must use the same simulation clock.
    monkeypatch.setattr(worker.reflection, "utcnow", lambda: clock)
    monkeypatch.setattr(worker, "get_settings", lambda: logged_in.settings)
    monkeypatch.setattr(worker, "refresh_memory_router_if_stale", AsyncMock())
    calls = []

    async def observe(config, *, messages, **opts):
        calls.append(messages[-1].content)
        yield ModelChunk(delta='{"action":"rest"}'), StreamOutcome()
        yield ModelChunk(done=True, finish_reason="stop"), StreamOutcome(text='{"action":"rest"}')

    monkeypatch.setattr(worker, "_MEMORY_ROUTER", SimpleNamespace(stream=observe))
    await _seed_day()

    async def ticks(minutes):
        nonlocal clock
        for minute in minutes:
            clock = _at(minute)
            await worker.handle_life_tick({})
            await worker.drain_outbox(only_topic=CONSIDER)
        return len(calls)

    first = await ticks([600])
    idle = await ticks(range(601, 611))
    next_event = await ticks([720])
    idle_again = await ticks([721, 722])
    print(
        "calls after new/10 idle ticks/next boundary/2 idle ticks",
        first,
        idle,
        next_event,
        idle_again,
    )
    assert (first, idle, next_event, idle_again) == (1, 1, 2, 2)
    assert calls[0] != calls[1]


@pytest.mark.parametrize("seconds_left", [1, 0])
async def test_schedule_choice_requires_a_live_claim_within_the_same_slot(logged_in, monkeypatch, seconds_left):
    clock = _at(600)
    monkeypatch.setattr(worker, "utcnow", lambda: clock)
    monkeypatch.setattr(worker.reflection, "utcnow", lambda: clock)
    monkeypatch.setattr(worker, "get_settings", lambda: logged_in.settings)
    model = Model({"action": "rest"})
    monkeypatch.setattr(worker, "_MEMORY_ROUTER", model)
    await _seed_day()
    await worker.handle_life_tick({})
    claim = await worker.claim_next_outbox_event(only_topic=CONSIDER)
    assert claim and claim.lease_until and clock < claim.lease_until < _at(630)
    clock = claim.lease_until - timedelta(seconds=seconds_left)
    assert await worker._run_claim(claim)
    assert len(model.inputs) == (1 if seconds_left else 0)


async def test_process_restarted_after_send_and_normal_delivery(logged_in, tmp_path):
    await _window()
    ledger = tmp_path / "synthetic-deliveries.txt"
    oid = await _candidate(draft="first", oid="qa_crash_before_receipt")

    async def run(mode):
        proc = await asyncio.create_subprocess_exec(
            sys.executable,
            "-m",
            __name__,
            logged_in.schema,
            mode,
            str(ledger),
            env={
                **os.environ,
                "LING_TEST_DATABASE_URL": logged_in.settings.database_url,
                "LING_DATABASE_URL": logged_in.settings.database_url,
            },
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.STDOUT,
        )
        out, _ = await asyncio.wait_for(proc.communicate(), timeout=30)
        print("worker", mode, "exit", proc.returncode, out.decode()[-1200:])
        return proc.returncode

    assert await run("crash") == 53 and ledger.read_text().splitlines() == ["first"]
    assert await run("fresh_again") == 0
    assert (await _settlement(oid))[0] == "uncertain"
    known = await _candidate(draft="second", oid="qa_normal_during_restart")
    assert await run("normal") == 0
    assert (await _settlement(known))[0] == "sent"
    assert await run("final_sweep") == 0
    assert ledger.read_text().splitlines() == ["first", "second"]


async def _dispatch_in_child(schema, mode, ledger):

    from ling.config import Settings
    from ling.infra.db import dispose_engine, init_engine
    from ling.kernel.proactive.dispatch import STALE_CLAIM_SECONDS, dispatch_pending
    from tests.integration.test_proactive_dispatch import ACTOR, SAFE_NOW, TZ, _Config, _Connector

    init_engine(Settings(db_search_path=schema))

    class LocalReceipt(_Connector):
        async def send(self, message):
            with Path(ledger).open("a", encoding="utf-8") as output:
                print(message.text, file=output, flush=True)
                os.fsync(output.fileno())
            if mode == "crash":
                os._exit(53)
            return await super().send(message)

    now = SAFE_NOW if mode == "crash" else SAFE_NOW + timedelta(seconds=STALE_CLAIM_SECONDS + 1)
    try:
        async with session_scope() as session:
            await dispatch_pending(
                session,
                actor_id=ACTOR,
                connector=LocalReceipt(),
                config_reader=_Config(enabled=True),
                subject_timezone=TZ,
                now=now,
            )
    finally:
        await dispose_engine()


async def test_pinned_draft_rechecks_actual_route_before_send(logged_in, monkeypatch):
    from ling.domains.intent.service import IntentService
    from ling.infra.models import Window
    from tests.integration.test_independent_activity import _base
    from tests.integration.test_onebot_loop import QQ_USER

    receiver, wid = await _base(logged_in, monkeypatch)
    before = len(receiver.sent)
    line = "你的铅笔资料找到了。"

    async def writer(*args, **kwargs):
        answer = "draft" if "输出 draft" in kwargs["messages"][0].content else line
        yield ModelChunk(delta=answer), StreamOutcome()
        yield ModelChunk(done=True, finish_reason="stop"), StreamOutcome(text=answer)

    monkeypatch.setattr(worker, "_MEMORY_ROUTER", SimpleNamespace(stream=writer))
    async with session_scope() as db:
        await IntentService(db, actor_id=logged_in.settings.actor_id).propose(
            kind="reach_out",
            source_kind="event",
            source_ref="test_lookup",
            goal="说说新找到的资料",
            window_id=wid,
            subject_id=logged_in.subject_id,
        )
    await worker.handle_intent_tick({})
    await worker.handle_proactive_draft({})
    async with session_scope() as db:
        window = await db.get(Window, wid)
        original = window.connector_window_ref
        window.connector_window_ref = original.rsplit(":", 1)[0] + ":991122"
    await worker.handle_proactive_dispatch({})
    assert len(receiver.sent) == before
    async with session_scope() as db:
        window = await db.get(Window, wid)
        window.connector_window_ref = original
    await worker.handle_proactive_dispatch({})
    await worker.handle_proactive_dispatch({})
    sent = receiver.sent[before:]
    assert len(sent) == 1
    assert sent[0]["action"] == "send_private_msg" and str(sent[0]["body"]["user_id"]) == QQ_USER
    assert line in str(sent[0]["body"])


if __name__ == "__main__":
    asyncio.run(_dispatch_in_child(*sys.argv[1:]))
