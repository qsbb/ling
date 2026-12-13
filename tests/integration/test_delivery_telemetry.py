"""轮次耗时只把平台实际确认的分段计作送达。"""

from types import SimpleNamespace

import httpx
import pytest

import ling.capabilities.chunking as chunking
import ling.kernel.bridge as bridge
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
