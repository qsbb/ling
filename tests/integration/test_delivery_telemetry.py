"""轮次耗时只把平台实际确认的分段计作送达。"""

import asyncio
from pathlib import Path
from types import SimpleNamespace

import httpx
import pytest
from sqlalchemy import select

import ling.capabilities.chunking as chunking
import ling.kernel.bridge as bridge
from ling.infra.db import session_scope
from ling.infra.models import DeliveryReceiptRow, Operation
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
    assert (completed["first_delivery_ms"] is not None) is has_id
    assert (completed["last_delivery_ms"] is not None) is has_id
    for key in (
        "turn_id", "attempt", "channel", "delivery_status", "parts_sent", "parts_total",
        "first_delivery_ms", "last_delivery_ms", "delivery_ms", "total_ms",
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
        first_delivery_ms=20, last_delivery_ms=20, delivery_ms=9, total_ms=24,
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
    assert (row["first_delivery_ms"], row["last_delivery_ms"]) == (20, 20)
    assert (row["delivery_ms"], row["total_ms"], row["total_latency_ms"]) == (9, 24, 24)
    assert store.summarize()["total_turns"] == 3
