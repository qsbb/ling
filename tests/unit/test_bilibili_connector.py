import asyncio
from datetime import UTC, datetime, timedelta
from time import monotonic
from types import SimpleNamespace
from unittest.mock import AsyncMock

import httpx
import pytest
from connectors.bilibili.__main__ import ROOM_INFO, Forwarder, event_from_message


def test_bilibili_keeps_account_and_display_name_separate():
    danmaku = SimpleNamespace(
        timestamp=1_795_294_801, msg_id="source-id", room_id=100200300,
        open_id="viewer-id", uname="同名观众", msg="聊配乐",
    )
    event = event_from_message("comment", danmaku)
    assert event["sender"] == {"id": "viewer-id", "name": "同名观众"}
    assert event["event_id"] == "source-id" and event["room_id"] == "100200300"


async def test_room_probe_requires_exact_room_and_keeps_credentials_local():
    returned_room = 100200300

    def platform(req):
        assert req.url == httpx.URL(ROOM_INFO, params={"room_id": "100200300"})
        assert "Authorization" not in req.headers
        return httpx.Response(200, json={"code": 0, "data": {"room_id": returned_room, "live_status": 1}})

    async with (
        httpx.AsyncClient(headers={"Authorization": "Bearer demo-source"}) as ling,
        httpx.AsyncClient(transport=httpx.MockTransport(platform)) as bilibili,
    ):
        forwarder = Forwarder(ling, bilibili, "bili-live")
        observed = await forwarder.room_status("100200300")
        assert observed["kind"] == "live_start"
        returned_room = 100200301
        assert await forwarder.room_status("100200300") is None


def test_collector_can_run_from_checkout_with_only_http_client():
    import subprocess
    import sys
    from pathlib import Path

    root = Path(__file__).resolve().parents[2]
    result = subprocess.run(
        [sys.executable, "-I", "-B", "-c", """
import httpx, runpy, sys
from pathlib import Path
root = Path.cwd()
# Emulate a fresh environment after loading the collector's HTTP dependency.
sys.path[:] = [str(root), *[
    path for path in sys.path if 'site-packages' not in path and Path(path).name != 'src'
]]
sys.argv = ['connectors.bilibili', '--help']
try:
    runpy.run_module('connectors.bilibili', run_name='__main__')
except SystemExit as exc:
    assert exc.code == 0
assert not {'ling.domains.world', 'ling.infra.db', 'sqlalchemy'} & set(sys.modules)
"""],
        capture_output=True, text=True, cwd=root, timeout=15,
    )
    assert result.returncode == 0, result.stderr
    assert "--instance" in result.stdout


def _message(event_id, *, age=0, room=42):
    return SimpleNamespace(
        timestamp=datetime.now(UTC).timestamp() - age, msg_id=event_id, room_id=room,
        open_id="viewer", uname="同名观众", msg="这次听到了",
    )


@pytest.mark.parametrize("mode", ["temporary", "lost_receipt", "unavailable", "switched", "disabled"])
async def test_forwarding_survives_brief_outage_and_keeps_session_binding(monkeypatch, mode):
    from ling.infra.models import LiveSessionRow
    from ling.kernel.live.events import CustomEvent
    from ling.kernel.live.room import receive_event

    room = LiveSessionRow(
        id="original", room_id="42", runtime={}, state="live",
        created_at=datetime.now(UTC) - timedelta(seconds=5),
    )
    posts = []
    polls = 0

    async def handler(request):
        nonlocal polls
        if request.method == "GET":
            polls += 1
            if polls == 2:
                sender.submit("gift", _message("during"))
            if polls == 3:
                sender.submit("comment", _message("later"))
            if polls == 4:
                raise asyncio.CancelledError
            current = "next" if mode == "switched" and polls >= 2 else "original"
            return httpx.Response(200, json={"session_id": current, "room_id": "42"})
        event = CustomEvent.model_validate_json(request.content)
        posts.append((event.session_id, event.event_id))
        if len(posts) == 1 and mode in {"temporary", "switched", "disabled"}:
            return httpx.Response(409 if mode == "disabled" else 503)
        if event.event_id == "first" and mode == "unavailable":
            return httpx.Response(503)
        result = receive_event(room, event, now=datetime.now(UTC))
        if len(posts) == 1 and mode == "lost_receipt":
            raise httpx.ReadTimeout("lost")
        return httpx.Response(200, json={"status": result})

    async with httpx.AsyncClient(
        base_url="https://example.test", transport=httpx.MockTransport(handler)
    ) as client:
        sender = Forwarder(client, client, "bili-live")
        sender.session_id = "original"
        sender.room_id = "42"
        sender.next_probe = monotonic() + 60
        sender.submit("comment", _message("first"))
        monkeypatch.setattr(asyncio, "sleep", AsyncMock())
        with pytest.raises(asyncio.CancelledError):
            await sender.run()
    if mode == "switched":
        assert posts == [("original", "first"), ("next", "later")]
        assert not room.runtime and sender.discarded == 3
    elif mode == "disabled":
        assert posts == [("original", "first"), ("original", "later")]
        assert sender.not_queued == 1
    elif mode == "unavailable":
        assert room.runtime["counts"] == {"gift": 1, "comment": 1}
        assert sender.queue.qsize() == 1
    else:
        assert [key for _, key in posts] == ["first", "first", "during", "later"]
        assert room.runtime["counts"] == {"gift": 1, "comment": 2}
        assert sender.queue.empty() and sender.unconfirmed == 1


async def test_expired_wrong_room_and_overflow_are_counted_without_posting():
    async with httpx.AsyncClient(transport=httpx.MockTransport(lambda req: pytest.fail())) as client:
        sender = Forwarder(client, client, "bili-live")
        sender.session_id = "original"
        sender.room_id = "42"
        sender.submit("comment", _message("wrong", room=43))
        for n in range(65):
            sender.submit("gift", _message(str(n), age=31))
        while not sender.queue.empty():
            await sender._drain()
        assert sender.discarded == 65 and sender.not_queued == 1


def test_late_replay_does_not_displace_newer_comment():
    from ling.infra.models import LiveSessionRow
    from ling.kernel.live.events import CustomEvent
    from ling.kernel.live.room import receive_event

    now = datetime.now(UTC)
    room = LiveSessionRow(id="s", room_id="42", runtime={}, state="live", created_at=now)
    for age in (0, 2):
        event = CustomEvent(
            session_id="s", **event_from_message("comment", _message(str(age), age=age))
        )
        assert receive_event(room, event, now=now) == "accepted"
    assert [comment["id"] for comment in room.runtime["queue"]] == ["0"]
    assert room.runtime["counts"] == {"comment": 2}
