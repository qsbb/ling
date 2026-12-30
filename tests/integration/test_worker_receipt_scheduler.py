"""挂起真实窗口摘要处理器，在它返回之前独立读回到期投递和后台积压。"""

import asyncio
import signal
from contextlib import nullcontext
from dataclasses import replace
from datetime import timedelta
from unittest.mock import AsyncMock, Mock

import pytest
from sqlalchemy import select

from ling import worker
from ling.infra.db import independent_session_scope, session_scope
from ling.infra.models import DeferredReply, DeliveryReceiptRow, Operation, OutboxEvent, utcnow
from ling.ops.worker_progress import worker_progress
from tests.integration.test_deferred_reply_flow import (
    _actor_messages,
    _CountingRouter,
    _schedule,
    _turns_in,
    _user_message,
    _web_window,
)
from tests.integration.test_delivery import FakeConnector
from tests.integration.test_window_summary import ORIGINAL, _read, _seed

pytestmark = pytest.mark.w0_web


def _install(monkeypatch, env, connector):
    signals = {}
    monkeypatch.setattr(asyncio.get_running_loop(), "add_signal_handler", signals.__setitem__)
    monkeypatch.setattr(worker, "init_engine", Mock())
    monkeypatch.setattr(worker, "get_settings", lambda: env.settings)
    monkeypatch.setattr(worker, "_MEMORY_ROUTER", object())
    for name in ("wait_for_schema", "init_memory_router", "refresh_memory_router_if_stale",
                 "enqueue_maintenance", "enqueue_window_summaries", "check_and_notify_alerts",
                 "dispose_engine", "_media_worker_loop"):
        monkeypatch.setattr(worker, name, AsyncMock(return_value=True))
    for path in ("onebot_intake.run_sync", "onebot_ipc.report_worker", "work.runtime.run"):
        monkeypatch.setattr(f"ling.kernel.{path}", AsyncMock())
    monkeypatch.setattr("ling.ops.event_archive.archive_events", lambda _: nullcontext())
    monkeypatch.setattr("ling.domains.goals.delivery_reconcile.RECONCILE_PAUSE_SECONDS", 0)
    monkeypatch.setattr(worker, "_group_reply_connector", AsyncMock(return_value=connector))
    job = next(job for job in worker.PERIODIC_JOBS if job.topic == "delivery.reconcile")
    monkeypatch.setattr(worker, "PERIODIC_JOBS", (replace(job, interval=0.05),))
    return signals


async def _start(monkeypatch, env, connector, release, timeline):
    signals = _install(monkeypatch, env, connector)
    entered = asyncio.Event()
    claim = worker.claim_next_outbox_event

    async def claimed(**kwargs):
        result = await claim(**kwargs)
        if result:
            timeline[f"{result.event_id}_claimed"] = utcnow()
        return result

    async def slow(router, config, original):
        timeline["model_started"] = utcnow()
        entered.set()
        await release.wait()
        timeline["model_finished"] = utcnow()
        return original + "（重写）"

    monkeypatch.setattr(worker, "claim_next_outbox_event", claimed)
    monkeypatch.setattr(worker, "_rewrite_summary", slow)
    await _seed("slow-window")
    timeline["slow_due"] = utcnow()
    async with session_scope() as db:
        db.add(OutboxEvent(id="slow", topic="window.summary", payload={"window_id": "slow-window"},
                           available_at=timeline["slow_due"]))
    task = asyncio.create_task(worker.run_forever(poll_seconds=0.01))
    try:
        await asyncio.wait_for(entered.wait(), timeout=5)
        # 在主消费者确实已进入模型调用以后才放入到期操作，排除启动时顺手核对。
        now = utcnow()
        timeline["receipt_due"] = now
        async with independent_session_scope() as db:
            assert (await db.get(OutboxEvent, "slow")).state == "in_flight"
            db.add(OutboxEvent(id="next", topic="window.summary", payload={"window_id": "slow-window"},
                               available_at=now - timedelta(minutes=3)))
            for key, due in (("ready", now), ("future", now + timedelta(hours=1))):
                db.add(Operation(
                    id=key, kind="delivery", actor_id=env.settings.actor_id, state="uncertain",
                    payload={"channel": "fake", "window_ref": "fake:private:456", "is_group": False,
                             "reconcile_next_at": due.isoformat()},
                ))
            # 串行续发阶段会标记缺失定位的计划，查回执阶段绝不能触碰它。
            db.add(Operation(id="plan", kind="delivery.pending", actor_id=env.settings.actor_id,
                             state="proposed", payload={}))
        return task, signals[signal.SIGTERM]
    except BaseException:
        task.cancel()
        await asyncio.gather(task, return_exceptions=True)
        raise


async def _snapshot():
    async with independent_session_scope() as db:
        state = {r.id: r.state for r in await db.scalars(select(Operation))}
        events = {r.id: r.state for r in await db.scalars(select(OutboxEvent))}
        receipts = list(await db.scalars(select(DeliveryReceiptRow)))
        progress = {r["name"]: r for r in await worker_progress(db, utcnow(), warning_minutes=1)}
        return state, events, receipts, progress


async def _until(predicate, timeout=3):
    async with asyncio.timeout(timeout):
        while True:
            snapshot = await _snapshot()
            if predicate(*snapshot):
                return snapshot
            await asyncio.sleep(0.01)


async def test_receipt_committed_before_slow_generation_returns(logged_in, monkeypatch):
    timeline = {}
    release, scan_finished = asyncio.Event(), asyncio.Event()
    connector = FakeConnector()
    dispatch = worker._guarded

    async def observe_batch(name, fn, payload):
        result = await dispatch(name, fn, payload)
        # 回执可以先于同一批的续发提交。整批结束前不能据一次读库断言没有续发。
        if name == "delivery.reconcile" and "query_started" in timeline and not scan_finished.is_set():
            timeline["batch_finished"] = utcnow()
            scan_finished.set()
        return result

    monkeypatch.setattr(worker, "_guarded", observe_batch)

    async def query(request):
        timeline["query_started"] = utcnow()
        async with independent_session_scope() as db:
            operation = await db.get(Operation, request.operation_id)
            timeline["receipt_claimed"] = operation.updated_at
            assert operation.payload["reconcile_claim_until"] and operation.state == "uncertain"
        return await FakeConnector.query_receipt(connector, request)

    monkeypatch.setattr(connector, "query_receipt", query)
    task, stop = await _start(monkeypatch, logged_in, connector, release, timeline)
    try:
        try:
            await asyncio.wait_for(scan_finished.wait(), timeout=1.5)
        except TimeoutError:
            # 同时记录释放后能否成功，区分调度停滞与夹具里根本没有可查回执。
            timeline["scan_timeout"] = utcnow()
        inside = await _snapshot()
        timeline["observed_inside"] = utcnow()
        release.set()
        after = await _until(lambda state, events, *_: (
            events["next"] == "done" and state["plan"] == "failed" and state["ready"] == "succeeded"
        ))
    finally:
        release.set()
        stop()
        await asyncio.wait_for(task, timeout=4)
    state, events, receipts, progress = inside
    async with independent_session_scope() as db:
        timeline["slow_done"] = (await db.get(OutboxEvent, "slow")).processed_at
    timeline["receipt_written"] = after[2][0].observed_at
    print("receipt timeline", sorted((v.isoformat(), k) for k, v in timeline.items()))
    print("before release", state, events, progress["worker_main"], progress["delivery_uncertain"])
    print("after release", after[0], after[1], after[3]["worker_main"])
    assert state["ready"] == "succeeded" and [(r.operation_id, r.state) for r in receipts] == [("ready", "delivered")]
    assert timeline["slow_due"] <= timeline["slow_claimed"] <= timeline["model_started"] < timeline["receipt_due"]
    assert timeline["receipt_due"] <= timeline["receipt_claimed"] <= timeline["query_started"]
    assert timeline["query_started"] <= timeline["receipt_written"]
    assert timeline["model_finished"] <= timeline["slow_done"] <= timeline["next_claimed"]
    assert "scan_timeout" not in timeline
    assert timeline["receipt_written"] <= timeline["batch_finished"]
    assert timeline["batch_finished"] <= timeline["observed_inside"] <= timeline["model_finished"]
    assert state["plan"] == "proposed" and state["future"] == "uncertain"
    assert events["slow"] == "in_flight" and events["next"] == "pending"
    assert progress["worker_main"]["state"] == "stalled" and progress["worker_main"]["active"] == 1
    assert progress["delivery_uncertain"]["value"] == 1
    assert after[1]["slow"] == "done" and after[3]["worker_main"]["state"] == "idle"
    assert (await _read("slow-window")).summary == ORIGINAL + "（重写）"
    assert connector.queried == ["ready"] and not connector.sent and len(after[2]) == 1


@pytest.mark.parametrize("shutdown", ["signal", "cancel"])
async def test_stopping_worker_releases_query_before_generation_returns(logged_in, monkeypatch, shutdown):
    release, entered, stopped = asyncio.Event(), asyncio.Event(), asyncio.Event()
    connector = FakeConnector()

    async def hang(request):
        connector.queried.append(request.operation_id)
        entered.set()
        try:
            await asyncio.Event().wait()
        finally:
            stopped.set()

    monkeypatch.setattr(connector, "query_receipt", hang)
    task, stop = await _start(monkeypatch, logged_in, connector, release, {})
    try:
        await asyncio.wait_for(entered.wait(), timeout=2)
        if shutdown == "signal":
            stop()
        else:
            task.cancel()
        await asyncio.wait_for(stopped.wait(), timeout=2)
        if shutdown == "signal":
            assert not task.done()
    finally:
        release.set()
        stop()
        if shutdown == "cancel":
            with pytest.raises(asyncio.CancelledError):
                await asyncio.wait_for(task, timeout=4)
        else:
            await asyncio.wait_for(task, timeout=4)
    state, events, receipts, _ = await _snapshot()
    assert events["slow"] == ("pending" if shutdown == "cancel" else "done")
    assert events["next"] == "pending"
    assert state["ready"] == "uncertain" and not receipts and connector.queried == ["ready"]
    async with independent_session_scope() as db:
        op = await db.get(Operation, "ready")
        assert "reconcile_attempts" not in op.payload and "reconcile_claim_until" not in op.payload
    recovery = FakeConnector()
    monkeypatch.setattr(worker, "_group_reply_connector", AsyncMock(return_value=recovery))
    await worker.handle_delivery_reconcile({})
    state, _, receipts, _ = await _snapshot()
    assert state["ready"] == "succeeded" and len(receipts) == 1
    assert recovery.queried == ["ready"] and not recovery.sent
    if shutdown == "signal":
        assert await worker.drain_outbox(only_topic="window.summary") == 1
        assert (await _snapshot())[1]["next"] == "done"


async def test_startup_lookup_stops_before_disposing_engine(logged_in, monkeypatch):
    entered, cancelled, allow_close = asyncio.Event(), asyncio.Event(), asyncio.Event()
    connector = FakeConnector()
    signals = _install(monkeypatch, logged_in, connector)

    async def lookup(request):
        entered.set()
        try:
            await asyncio.Event().wait()
        finally:
            cancelled.set()
            await allow_close.wait()

    monkeypatch.setattr(connector, "query_receipt", lookup)
    async with session_scope() as db:
        db.add(Operation(id="first", kind="delivery", actor_id=logged_in.settings.actor_id, state="uncertain",
                         payload={"channel": "fake", "window_ref": "fake:private:456"}))
    task = asyncio.create_task(worker.run_forever())
    try:
        await asyncio.wait_for(entered.wait(), timeout=4)
        signals[signal.SIGINT]()
        await asyncio.wait_for(cancelled.wait(), timeout=2)
        worker.dispose_engine.assert_not_awaited()
    finally:
        allow_close.set()
        await asyncio.wait_for(task, timeout=3)
    worker.dispose_engine.assert_awaited_once()
    async with independent_session_scope() as db:
        op = await db.get(Operation, "first")
        assert op.state == "uncertain" and "reconcile_claim_until" not in op.payload
        assert not await db.scalar(select(DeliveryReceiptRow))


@pytest.mark.parametrize("topic", ["media.describe", "attention.tick"])
async def test_deferred_deadline_survives_a_blocked_periodic_job(logged_in, monkeypatch, topic):
    """在前一个任务运行期间才到期。清理或领取均走实际后台入口。"""
    job = next(j for j in worker.PERIODIC_JOBS if j.topic == "deferred.reply.sweep")
    connector = FakeConnector()
    signals = _install(monkeypatch, logged_in, connector)
    router = _CountingRouter()
    # 主队列尚未走到它的配置刷新。延后任务必须用领取时可用的模型。
    async def reload():
        monkeypatch.setattr(worker, "_MEMORY_ROUTER", router)

    refresh = AsyncMock(side_effect=reload)
    monkeypatch.setattr(worker, "refresh_memory_router_if_stale", refresh)
    monkeypatch.setattr(worker, "drain_outbox", AsyncMock(return_value=0))
    entered, release, settled = asyncio.Event(), asyncio.Event(), asyncio.Event()
    await _web_window()
    await _user_message("win_def", sequence=1)

    async def slow(payload):
        entered.set()
        await release.wait()

    async def sweep(payload):
        await job.run(payload)
        async with independent_session_scope() as db:
            state = await db.scalar(select(DeferredReply.state))
        if state in {"delivered", "failed", "cancelled"}:
            settled.set()

    jobs = (*worker.PERIODIC_JOBS, worker.PeriodicJob(topic, slow, {}, 60),
            replace(job, interval=0.05, run=sweep))
    monkeypatch.setattr(worker, "PERIODIC_JOBS", jobs)
    task = asyncio.create_task(worker.run_forever(poll_seconds=0.01))
    try:
        await asyncio.wait_for(entered.wait(), timeout=4)
        scheduled = await _schedule(now=utcnow() - timedelta(seconds=45))
        try:
            await asyncio.wait_for(settled.wait(), timeout=4)
        except TimeoutError:
            # 前一任务占满了已经登记的窗口，模拟它在截止时才结束。
            monkeypatch.setattr(worker, "utcnow", lambda: scheduled.hard_deadline_at)
            release.set()
            await asyncio.wait_for(settled.wait(), timeout=3)
        async with independent_session_scope() as db:
            row = await db.get_one(DeferredReply, scheduled.id)
            assert row.state == "delivered", row.reason
        assert not release.is_set()
    finally:
        signals[signal.SIGTERM]()
        release.set()
        await asyncio.wait_for(task, timeout=4)
    refresh.assert_awaited_once()
    assert router.calls == 1 and await _turns_in("win_def") == 1
    assert await _actor_messages("win_def") == [router.reply]
    assert not connector.sent


@pytest.mark.parametrize("shutdown", ["signal", "cancel"])
async def test_deferred_turn_shuts_down_before_database_disposal(logged_in, monkeypatch, shutdown):
    job = next(j for j in worker.PERIODIC_JOBS if j.topic == "deferred.reply.sweep")
    signals = _install(monkeypatch, logged_in, FakeConnector())
    monkeypatch.setattr(worker, "PERIODIC_JOBS", (replace(job, interval=0.05),))
    entered, release, polled = asyncio.Event(), asyncio.Event(), asyncio.Event()
    active = []

    class Router(_CountingRouter):
        async def stream(self, *args, **kwargs):
            active.append(asyncio.current_task())
            entered.set()
            await release.wait()
            async for item in super().stream(*args, **kwargs):
                yield item

    async def poll(**kwargs):
        if entered.is_set():
            polled.set()
        return 0

    disposed = []

    async def dispose():
        disposed.append(all(t.done() for t in active))

    router = Router()
    monkeypatch.setattr(worker, "_MEMORY_ROUTER", router)
    monkeypatch.setattr(worker, "drain_outbox", poll)
    monkeypatch.setattr(worker, "dispose_engine", dispose)
    await _web_window()
    await _user_message("win_def", sequence=1)
    await _schedule(now=utcnow() - timedelta(seconds=45))
    task = asyncio.create_task(worker.run_forever(poll_seconds=0.01))
    try:
        await asyncio.wait_for(polled.wait(), timeout=4)
        if shutdown == "signal":
            signals[signal.SIGTERM]()
            release.set()
            await asyncio.wait_for(task, timeout=4)
        else:
            task.cancel()
            with pytest.raises(asyncio.CancelledError):
                await asyncio.wait_for(task, timeout=4)
        assert disposed == [True]
        assert len(active) == 1
        assert await _actor_messages("win_def") == ([router.reply] if shutdown == "signal" else [])
    finally:
        if not task.done():
            task.cancel()
        for running in active:
            if not running.done():
                running.cancel()
        await asyncio.gather(task, *active, return_exceptions=True)


async def test_slow_periodic_handler_does_not_delay_or_duplicate_lookups(logged_in, monkeypatch):
    entered, release = asyncio.Event(), asyncio.Event()
    connector = FakeConnector()
    signals = _install(monkeypatch, logged_in, connector)
    reconcile, = worker.PERIODIC_JOBS

    async def slow(payload):
        entered.set()
        await release.wait()

    monkeypatch.setitem(worker.HANDLERS, "attention.tick", slow)
    monkeypatch.setattr(worker, "PERIODIC_JOBS", (reconcile, worker.PeriodicJob("attention.tick", slow, {}, 60)))
    task = asyncio.create_task(worker.run_forever(poll_seconds=0.01))
    try:
        await asyncio.wait_for(entered.wait(), timeout=4)
        for key in ("one", "two"):
            async with independent_session_scope() as db:
                db.add(Operation(
                    id=key, kind="delivery", actor_id=logged_in.settings.actor_id, state="uncertain",
                    payload={"channel": "fake", "window_ref": "fake:private:789"},
                ))
            _, _, receipts, _ = await _until(lambda state, *_, key=key: state[key] == "succeeded")
            assert [r.operation_id for r in receipts].count(key) == 1
            assert not release.is_set()
        assert connector.queried == ["one", "two"] and not connector.sent
    finally:
        release.set()
        signals[signal.SIGTERM]()
        await asyncio.wait_for(task, timeout=3)
