import asyncio
import socket
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace

import httpx
import pytest
from connectors.bilibili.__main__ import Forwarder
from connectors.desktop.companion import DesktopCompanion
from connectors.stage.daemon import StageAgent
from connectors.stage.obs import StageError

from ling.ops.transport import transport_problem


@pytest.mark.parametrize(
    ("response", "expected"),
    [
        (httpx.Response(429, text="private-example"), "HTTP 429"),
        (httpx.Response(200, json={"code": -509, "message": "private-example"}), "限流"),
        (httpx.Response(200, json={"code": -400, "message": "private-example"}), "错误码 -400"),
        (httpx.Response(200, json=["private-example"]), "JSON 对象"),
        (httpx.Response(200, json={"code": 0, "data": {"room_id": "private-example"}}), "房间号"),
        (httpx.Response(200, json={"code": 0, "data": {"room_id": 1, "live_status": []}}), "直播状态"),
    ],
)
async def test_bilibili_reports_room_probe_failures_without_payload(response, expected, caplog):
    async with httpx.AsyncClient(transport=httpx.MockTransport(lambda _: response)) as client:
        forwarder = Forwarder(client, client, "test")
        assert await forwarder.room_status("1") is None
    assert expected in caplog.text and "private-example" not in caplog.text


async def test_desktop_logs_first_failure_and_changes_without_address(monkeypatch, caplog):
    replies = iter([503, 503, 502, 403])

    def server(request):
        return httpx.Response(next(replies), text="private-example")

    async def skip_sleep(_):
        return None

    monkeypatch.setattr(asyncio, "sleep", skip_sleep)
    async with httpx.AsyncClient(
        transport=httpx.MockTransport(server), base_url="https://private-example.invalid",
    ) as client:
        companion = DesktopCompanion(client, SimpleNamespace(ready=lambda: True))
        with pytest.raises(httpx.HTTPStatusError) as raised:
            await companion.run()
        assert "访问被拒绝" in transport_problem(raised.value)
    assert caplog.text.count("HTTP 503") == 1
    assert "HTTP 502" in caplog.text
    assert "private-example" not in caplog.text + transport_problem(raised.value)


async def test_stage_preserves_uncertainty_and_distinguishes_config_from_refusal(tmp_path, caplog):
    async def stream_server():
        return "private-example"

    async def start_stream():
        raise StageError("OBS WebSocket 认证失败")

    stage = SimpleNamespace(stream_server=stream_server, start_stream=start_stream, output_serial=0)
    async with httpx.AsyncClient() as http:
        agent = StageAgent(http, instance="test", state_dir=tmp_path, stream_server="other")
        agent.deadline = (datetime.now(UTC) + timedelta(minutes=1)).isoformat()
        assert await agent._start(stage) == "blocked"
        assert "与本场授权不一致" in caplog.text
        agent.stream_server = "private-example"
        assert await agent._start(stage) == "uncertain"
        assert "OBS WebSocket 认证失败" in caplog.text
        assert "private-example" not in caplog.text


@pytest.mark.parametrize(
    ("cause", "hint"),
    [
        (socket.gaierror("private-example"), "主机名解析"),
        (ConnectionRefusedError("private-example"), "连接被拒绝"),
        (ConnectionResetError("private-example"), "中断了连接"),
    ],
)
def test_http_client_wrapped_network_cause(cause, hint):
    exc = httpx.ConnectError("private-example")
    exc.__cause__ = cause
    assert hint in transport_problem(exc)
    assert "private-example" not in transport_problem(exc)
