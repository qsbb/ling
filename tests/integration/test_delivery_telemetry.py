"""轮次耗时只把平台实际确认的分段计作送达。"""

import asyncio
import time
from datetime import datetime, timedelta
from pathlib import Path
from types import SimpleNamespace

import httpx
import pytest
from sqlalchemy import select

import ling.capabilities.chunking as chunking
import ling.kernel.bridge as bridge
from ling.capabilities.delivery import DeliveryService
from ling.infra.db import independent_session_scope, session_scope
from ling.infra.models import DeliveryReceiptRow, ModelCallEvidence, Operation, Turn, Window, utcnow
from ling.kernel.turn import TurnCoordinator
from ling.ops.turn_telemetry import TURN_TELEMETRY_FILENAME, TurnTelemetryStore
from tests.integration.conftest import TestEnv
from tests.integration.test_onebot_loop import (
    _LONG_REPLY,
    FakeOneBot,
    _bind,
    _event_body,
    _install,
    _LongReplyRouter,
    _post,
)

pytestmark = pytest.mark.w0_web


@pytest.mark.parametrize(("failure", "status"), [(None, "confirmed"), (1, "failed"), (2, "partial")])
async def test_delivery_observes_actual_acknowledgements(
    logged_in: TestEnv, monkeypatch: pytest.MonkeyPatch, failure: int | None, status: str,
) -> None:
    # The bridge's own clock advances only while the channel processes a send.
    # Receipt N is at N * 25 ms and a failed send takes time but confirms nothing.
    now = 100.0
    monkeypatch.setattr(bridge, "time", SimpleNamespace(monotonic=lambda: now))
    monkeypatch.setattr(chunking, "PART_DELAY_SECONDS", 0.0)
    bridge.reset_send_gates()

    class Channel(FakeOneBot):
        async def handler(self, request: httpx.Request) -> httpx.Response:
            nonlocal now
            now += 0.025
            if len(self.sent) + 1 == failure:
                self._fail_after = failure
            return await super().handler(request)

    channel = Channel()
    _install(logged_in, channel)
    await _bind(logged_in)
    router = _LongReplyRouter(logged_in.app.state.router, long_text=_LONG_REPLY)
    monkeypatch.setattr(logged_in.app.state, "router", router)
    try:
        body = (await _post(logged_in, _event_body(message="今天过得怎么样"))).json()
    finally:
        bridge.reset_send_gates()

    assert body["parts_total"] >= 2 and router.generation_calls > 0
    count = body["parts_total"] if failure is None else failure - 1
    assert body["parts_sent"] == count
    assert len(channel.sent) == (failure or count)
    store = TurnTelemetryStore(logged_in.settings.data_dir / TURN_TELEMETRY_FILENAME)
    timing = store.get(body["turn_id"], attempt=1)
    assert timing is not None
    assert timing["delivery_status"] == status
    assert timing["parts_sent"] == count and timing["parts_total"] == body["parts_total"]
    assert timing["delivery_ms"] == len(channel.sent) * 25
    assert timing["first_delivery_ms"] == (25 if count else None)
    if count:
        assert timing["reply_wait_ms"] >= timing["first_delivery_ms"]
    else:
        assert timing["reply_wait_ms"] is None
    response = await logged_in.client.get("/v1/logs/performance", params={"turn_id": body["turn_id"]})
    assert response.json()["items"][0]["reply_wait_ms"] == timing["reply_wait_ms"]
    assert timing["last_delivery_ms"] == (count * 25 if count else None)
    assert timing["total_ms"] == timing["delivery_ms"]
    assert _LONG_REPLY not in str(timing)


@pytest.mark.parametrize("has_id", [True, False])
async def test_platform_receipt_before_generation_metrics(
    logged_in: TestEnv, monkeypatch: pytest.MonkeyPatch, has_id: bool,
) -> None:
    # 终帧已经发布，后台任务尚未登记生成耗时。让投递独立结束后再放行。
    closing = asyncio.get_running_loop().create_future()
    resume = asyncio.Event()
    clear = TurnCoordinator._clear_stop_marker

    async def hold_metrics(self: TurnCoordinator, turn_id: str, attempt: int) -> None:
        await clear(self, turn_id, attempt)
        closing.set_result(asyncio.current_task())
        await resume.wait()

    class Channel(FakeOneBot):
        async def handler(self, request: httpx.Request) -> httpx.Response:
            reply = await super().handler(request)
            if has_id:
                return reply
            return httpx.Response(200, json={"status": "ok", "retcode": 0, "data": {}})

    channel = Channel()
    _install(logged_in, channel)
    await _bind(logged_in)
    router = _LongReplyRouter(logged_in.app.state.router, long_text="今天过得很好。")
    monkeypatch.setattr(logged_in.app.state, "router", router)
    monkeypatch.setattr(TurnCoordinator, "_clear_stop_marker", hold_metrics)
    store = TurnTelemetryStore(logged_in.settings.data_dir / TURN_TELEMETRY_FILENAME)
    bridge.reset_send_gates()
    try:
        async with asyncio.timeout(bridge.TURN_WAIT_TIMEOUT_SECONDS):
            body = (await _post(logged_in, _event_body(message="今天过得怎么样"))).json()
            finalizer = await closing
            early = store.get(body["turn_id"], attempt=1)
    finally:
        resume.set()
        bridge.reset_send_gates()
    await finalizer

    # 没有消息 id 时会立即查一次历史。一次发送和一次对账属于同一操作。
    actions = [request["action"] for request in channel.sent]
    assert actions == (["send_private_msg"] if has_id else ["send_private_msg", "get_friend_msg_history"])
    assert body["parts_total"] == 1 and body["parts_sent"] == int(has_id)
    assert body["delivered"] is has_id
    async with session_scope() as session:
        op = (await session.scalars(select(Operation).where(
            Operation.payload["reply_plan"].as_string() == f"plan_{body['turn_id']}",
        ))).one()
        assert op.payload["reply_attempt"] == 1
        assert op.state == ("succeeded" if has_id else "uncertain")
        receipts = (await session.execute(
            select(DeliveryReceiptRow.state, DeliveryReceiptRow.platform_message_id)
            .where(DeliveryReceiptRow.operation_id == op.id)
        )).all()
        assert receipts == ([("delivered", "9001")] if has_id else [("uncertain", None)] * 2)

    completed = store.get(body["turn_id"], attempt=1)
    assert completed is not None
    assert completed["delivery_status"] == ("confirmed" if has_id else "uncertain")
    assert early is not None and early["compile_ms"] is None
    assert completed["channel"] == "onebot" and completed["compile_ms"] is not None
    assert completed["delivery_ms"] is not None and completed["total_ms"] is not None
    assert completed["parts_sent"] == int(has_id) and completed["parts_total"] == 1
    assert (completed["reply_wait_ms"] is not None) is has_id
    assert (completed["first_delivery_ms"] is not None) is has_id
    assert (completed["last_delivery_ms"] is not None) is has_id
    for key in (
        "turn_id", "attempt", "channel", "delivery_status", "parts_sent", "parts_total",
        "reply_wait_ms", "first_delivery_ms", "last_delivery_ms", "delivery_ms", "total_ms",
    ):
        assert completed[key] == early[key], key
    response = await logged_in.client.get("/v1/telemetry/turns")
    assert response.status_code == 200
    assert response.json()["recent"] == [completed]
    assert response.json()["summary"]["total_turns"] == 1


@pytest.mark.parametrize("delivery_first", [True, False])
def test_receipt_and_generation_share_only_the_same_attempt(tmp_path: Path, delivery_first: bool) -> None:
    path = tmp_path / TURN_TELEMETRY_FILENAME
    store = TurnTelemetryStore(path)
    store.record(turn_id="a", attempt=1, channel="onebot")

    def record_generation() -> None:
        TurnTelemetryStore(path).record(
            turn_id="a", attempt=2, channel="onebot", model_id="demo", llm_ms=12,
            total_ms=15, prompt_tokens=16, cached_tokens=4,
        )

    if not delivery_first:
        record_generation()
    assert store.record_delivery(
        turn_id="a", attempt=2, channel="onebot", delivery_status="partial",
        reply_wait_ms=220, first_delivery_ms=20, last_delivery_ms=20, delivery_ms=9, total_ms=24,
        parts_sent=1, parts_total=2,
    )
    store.record(turn_id="b", attempt=2, channel="onebot")
    if delivery_first:
        record_generation()

    first, other = store.get("a", attempt=1), store.get("b", attempt=2)
    assert first is not None and first["delivery_status"] == "unknown"
    assert other is not None and other["delivery_status"] == "unknown"
    row = store.get("a", attempt=2)
    assert row is not None
    assert (row["model_id"], row["llm_ms"], row["cache_hit_ratio"]) == ("demo", 12, 0.25)
    assert (row["delivery_status"], row["parts_sent"], row["parts_total"]) == ("partial", 1, 2)
    assert row["reply_wait_ms"] == 220 and first["reply_wait_ms"] is None
    assert (row["first_delivery_ms"], row["last_delivery_ms"]) == (20, 20)
    assert (row["delivery_ms"], row["total_ms"], row["total_latency_ms"]) == (9, 24, 24)
    assert store.summarize()["total_turns"] == 3


@pytest.fixture
async def generation_recorded(monkeypatch: pytest.MonkeyPatch) -> asyncio.Event:
    """重放前先取得生成统计，避免把迟到的编译耗时当作重放副作用。"""
    loop = asyncio.get_running_loop()
    written = asyncio.Event()
    record = TurnTelemetryStore.record

    def observe(self, **kwargs):
        row = record(self, **kwargs)
        loop.call_soon_threadsafe(written.set)
        return row

    monkeypatch.setattr(TurnTelemetryStore, "record", observe)
    return written


@pytest.mark.parametrize("initial", ["uncertain", "partial", "failed"])
async def test_resume_updates_original_delivery_evidence(
    logged_in: TestEnv, monkeypatch: pytest.MonkeyPatch, initial: str, generation_recorded: asyncio.Event,
) -> None:
    found = False
    failures = {"failed": {1, 3}, "partial": {2}, "uncertain": set()}[initial]
    actions = []

    class Channel(FakeOneBot):
        async def handler(self, request: httpx.Request) -> httpx.Response:
            action = request.url.path.rsplit("/", 1)[-1]
            actions.append(action)
            if action == "get_friend_msg_history":
                message = {
                    "message_id": 9001, "time": int(time.time()),
                    "message": self.sent[0]["body"]["message"], "sender": {"user_id": 10001},
                }
                return httpx.Response(200, json={
                    "status": "ok", "retcode": 0, "data": {"messages": [message] if found else []},
                })
            reply = await super().handler(request)
            if initial == "uncertain":
                return httpx.Response(200, json={"status": "ok", "retcode": 0, "data": {}})
            if len(self.sent) in failures:
                return httpx.Response(200, json={"status": "failed", "retcode": 100, "data": None})
            return httpx.Response(200, json={
                **reply.json(), "data": {"message_id": 9000 + len(self.sent)},
            })

    channel = Channel()
    connector = _install(logged_in, channel)
    await _bind(logged_in)
    text = "今天过得很好。" if initial == "uncertain" else _LONG_REPLY
    router = _LongReplyRouter(logged_in.app.state.router, long_text=text)
    monkeypatch.setattr(logged_in.app.state, "router", router)
    monkeypatch.setattr(chunking, "PART_DELAY_SECONDS", 0.0)
    event = _event_body(message="今天过得怎么样")
    store = TurnTelemetryStore(logged_in.settings.data_dir / TURN_TELEMETRY_FILENAME)
    bridge.reset_send_gates()
    try:
        first = (await _post(logged_in, event)).json()
        await asyncio.wait_for(generation_recorded.wait(), bridge.TURN_WAIT_TIMEOUT_SECONDS)
        tid = first["turn_id"]
        total = first["parts_total"]
        before = store.get(tid, attempt=1)
        assert before is not None and before["delivery_status"] == initial
        assert (before["parts_sent"], total) == {"partial": (1, 2), "uncertain": (0, 1), "failed": (0, 2)}[initial]
        # 假路由不写模型调用证据。放入同轮、另一次尝试和另一轮的三个观察点。
        async with independent_session_scope() as session:
            for key, ref, attempt in [("current", tid, 1), ("newer", tid, 2), ("other", "other", 1)]:
                session.add(ModelCallEvidence(
                    id=key, kind="reply", reference=ref, attempt=attempt, sources=[], data={},
                    created_at=utcnow(), delivery=initial if key == "current" else "unknown",
                ))
        if initial == "uncertain":
            unresolved = (await _post(logged_in, event)).json()
            assert not unresolved["delivered"] and len(channel.sent) == 1
            assert store.get(tid, attempt=1)["delivery_status"] == "uncertain"
            found = True
            async with session_scope() as session:
                op = (await session.scalars(select(Operation).where(
                    Operation.payload["reply_plan"].as_string() == f"plan_{tid}",
                ))).one()
                assert (await DeliveryService(session).reconcile(connector, op.id)).delivered

        if initial == "failed":
            # 只有第一段在重投后成功，第二段仍被拒绝，整轮不能提前确认。
            retry = (await _post(logged_in, event)).json()
            assert not retry["delivered"] and retry["parts_sent"] == 1
            mid = store.get(tid, attempt=1)
            assert mid is not None and (mid["delivery_status"], mid["parts_sent"]) == ("partial", 1)
            async with independent_session_scope() as session:
                assert (await session.get_one(ModelCallEvidence, "current")).delivery == "partial"

        resumed = (await _post(logged_in, event)).json()
        assert resumed["turn_id"] == tid and resumed["delivered"]
        assert resumed["parts_sent"] == resumed["parts_total"] == total
        completed = store.get(tid, attempt=1)
        assert (await _post(logged_in, event)).json()["duplicate"]
        assert router.generation_calls == 1
        assert actions == (
            ["send_private_msg", "get_friend_msg_history", "get_friend_msg_history"]
            if initial == "uncertain" else ["send_private_msg"] * (total + len(failures))
        )
        assert channel.sent.count(channel.sent[0]) == (2 if initial == "failed" else 1)
        async with independent_session_scope() as session:
            observed = (await session.execute(select(ModelCallEvidence.id, ModelCallEvidence.delivery)
                .where(ModelCallEvidence.id.in_(("current", "newer", "other"))))).all()
        assert dict(observed) == {"current": "confirmed", "newer": "unknown", "other": "unknown"}
        assert completed is not None and completed["delivery_status"] == "confirmed"
        assert completed["parts_sent"] == completed["parts_total"] == total
        for key in ("channel", "delivery_ms", "total_ms", "reply_wait_ms", "first_delivery_ms", "last_delivery_ms"):
            assert completed[key] == before[key], key
        assert store.list_recent() == [completed]
    finally:
        bridge.reset_send_gates()


@pytest.mark.parametrize("committed", [True, False])
async def test_replay_checks_receipt_after_lost_commit_response(
    logged_in: TestEnv, monkeypatch: pytest.MonkeyPatch, committed: bool, generation_recorded: asyncio.Event,
) -> None:
    channel = FakeOneBot()
    _install(logged_in, channel)
    await _bind(logged_in)
    router = _LongReplyRouter(logged_in.app.state.router, long_text="等会儿见。")
    monkeypatch.setattr(logged_in.app.state, "router", router)
    event = _event_body(message="等会儿见吗")
    deliver = DeliveryService.deliver
    interrupted = []

    async def interrupt_commit(self, **kwargs):
        outcome = await deliver(self, **kwargs)
        session = self._session
        commit = session.commit

        async def interrupt():
            session.commit = commit
            if committed:
                await commit()
            else:
                await session.rollback()
            interrupted.append(outcome.operation_id)
            raise ConnectionError("投递事务中断")

        session.commit = interrupt
        return outcome

    with monkeypatch.context() as fault:
        fault.setattr(DeliveryService, "deliver", interrupt_commit)
        assert not (await _post(logged_in, event)).json()["accepted"]
    await asyncio.wait_for(generation_recorded.wait(), bridge.TURN_WAIT_TIMEOUT_SECONDS)
    assert len(interrupted) == 1
    store = TurnTelemetryStore(logged_in.settings.data_dir / TURN_TELEMETRY_FILENAME)
    (before,) = store.list_recent()
    assert before["delivery_status"] == "unknown" and before["parts_sent"] is None
    replay = (await _post(logged_in, event)).json()
    assert replay["turn_id"] == before["turn_id"] and replay["delivered"] is committed
    assert len(channel.sent) == router.generation_calls == 1
    async with independent_session_scope() as session:
        receipts = (await session.execute(select(
            DeliveryReceiptRow.operation_id, DeliveryReceiptRow.state,
        ))).all()
        assert receipts == ([(interrupted[0], "delivered")] if committed else [])
    (row,) = (await logged_in.client.get("/v1/telemetry/turns")).json()["recent"]
    assert row == store.get(before["turn_id"], attempt=1)
    expected = dict(before)
    if committed:
        expected.update(delivery_status="confirmed", parts_sent=1, parts_total=1)
    assert row == expected


def test_resumed_delivery_matches_original_channel_and_plan(tmp_path: Path) -> None:
    store = TurnTelemetryStore(tmp_path / TURN_TELEMETRY_FILENAME)
    store.record(turn_id="a", channel="onebot", attempt=2, total_ms=7)
    args = dict(
        turn_id="a", attempt=2, delivery_ms=None, first_delivery_ms=None,
        last_delivery_ms=None, total_ms=None, parts_sent=1, parts_total=2, delivery_status="partial",
    )
    assert not store.record_delivery(channel="qqbot", **args)
    assert store.get("a", attempt=2)["delivery_status"] == "unknown"
    assert store.record_delivery(channel="onebot", **args)
    assert not store.record_delivery(channel="onebot", **dict(args, parts_total=1, delivery_status="confirmed"))
    assert store.get("a", attempt=2)["delivery_status"] == "partial"
    assert store.record_delivery(channel="onebot", **dict(args, parts_sent=2, delivery_status="confirmed"))
    assert store.record_delivery(channel="onebot", **args)
    (row,) = store.list_recent()
    assert (row["delivery_status"], row["parts_sent"], row["parts_total"]) == ("confirmed", 2, 2)
    assert row["total_ms"] == 7 and row["delivery_ms"] is None


@pytest.mark.parametrize(("ordinals", "status", "count"), [
    ((2,), "uncertain", 0), ((1,), "partial", 1), ((1, 2), "confirmed", 2),
])
async def test_closed_stream_observes_only_contiguous_committed_parts(
    logged_in: TestEnv, monkeypatch: pytest.MonkeyPatch, ordinals: tuple[int, ...], status: str, count: int,
) -> None:
    """模拟投递已落库但终帧丢失。桥从 PG 读回连续段，不能再外发。"""
    channel = FakeOneBot()
    _install(logged_in, channel)
    await _bind(logged_in)
    store = TurnTelemetryStore(logged_in.settings.data_dir / TURN_TELEMETRY_FILENAME)

    async def closed_stream(self, *, window_id, turn_id, subject_id, **kwargs):
        async with independent_session_scope() as session:
            window = await session.get_one(Window, window_id)
            turn = await session.get_one(Turn, turn_id)
            turn.state = "completed"
            for ordinal in ordinals:
                op = Operation(
                    id=f"op_{ordinal}", kind="delivery", state="succeeded", actor_id=window.actor_id,
                    subject_id=subject_id, payload={
                        "reply_plan": f"plan_{turn_id}", "reply_attempt": turn.attempt,
                        "channel": window.channel, "window_ref": window.platform_reference,
                        "target_instance_id": window.origin_instance_id,
                        "parts_total": 2, "part_ordinal": ordinal,
                    },
                )
                session.add_all([op, DeliveryReceiptRow(
                    id=f"receipt_{ordinal}", operation_id=op.id, channel=window.channel, state="delivered",
                )])
            store.record(turn_id=turn_id, attempt=turn.attempt, channel=window.channel)
        queue = asyncio.Queue()
        queue.put_nowait(None)
        return queue

    monkeypatch.setattr(TurnCoordinator, "run_turn", closed_stream)
    response = (await _post(logged_in, _event_body())).json()
    assert not channel.sent
    assert response["delivered"] is (count == 2)
    (row,) = store.list_recent()
    assert row["turn_id"] == response["turn_id"]
    assert (row["delivery_status"], row["parts_sent"], row["parts_total"]) == (status, count, 2)
    assert row["first_delivery_ms"] is row["last_delivery_ms"] is row["delivery_ms"] is None

def test_reply_wait_needs_an_inbound_time_and_a_fresh_receipt(monkeypatch: pytest.MonkeyPatch) -> None:
    now = 42.0
    monkeypatch.setattr(bridge, "time", SimpleNamespace(monotonic=lambda: now))
    for received in (None, datetime(2026, 1, 1), utcnow() + timedelta(days=1)):
        missing = bridge._ReceiptTimes.start(received)
        missing.confirm()
        assert missing.reply_wait_ms is None
    timing = bridge._ReceiptTimes.start(utcnow() - timedelta(seconds=3))
    assert timing.reply_wait_ms is None
    now += 0.25
    timing.confirm()
    first = timing.reply_wait_ms
    assert first is not None and first >= 3250
    now += 1
    timing.confirm()
    assert timing.first_ms == 250 and timing.reply_wait_ms == first
