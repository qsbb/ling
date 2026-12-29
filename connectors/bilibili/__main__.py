from __future__ import annotations

import argparse
import asyncio
import hmac
import json
import logging
import os
import re
import sys
from datetime import UTC, datetime
from importlib.util import find_spec
from pathlib import Path
from time import monotonic
from typing import Any

import httpx

# The documented checkout command runs in the collector's minimal environment.
if find_spec("ling") is None:
    sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "src"))

from ling.ops.bili_poll import BiliPollBackoff
from ling.ops.transport import transport_problem
from ling.ports.live_events import within_event_window

logger = logging.getLogger(__name__)
PLATFORM_EVENTS = {"live_start", "live_end"}
ROOM_INFO = "https://api.live.bilibili.com/room/v1/Room/get_info"


def event_from_message(kind: str, message: Any) -> dict:
    timestamp = int(message.timestamp)
    event: dict[str, Any] = {
        "kind": kind,
        "event_id": str(message.msg_id or f"{kind}:{message.room_id}:{timestamp}:{message.open_id}"),
        "room_id": str(message.room_id),
        "occurred_at": datetime.fromtimestamp(timestamp, UTC).isoformat(),
    }
    if kind == "comment":
        event["text"] = message.msg[:500]
        event["sender"] = {"id": message.open_id or None, "name": message.uname or None}
    return event


class Forwarder:
    def __init__(
        self, http: httpx.AsyncClient, room_http: httpx.AsyncClient, instance: str,
        *, signing_secret: str = "",
    ) -> None:
        self.http = http
        self.room_http = room_http
        self.path = f"/v1/custom/{instance}"
        self.signing_secret = signing_secret.encode()
        self.queue: asyncio.Queue[tuple[dict, str, bool]] = asyncio.Queue(maxsize=64)
        self.unconfirmed = 0
        self.not_queued = 0
        self.discarded = 0
        self.session_id: str | None = None
        self.room_id: str | None = None
        self.platform: tuple[dict, str] | None = None
        self.next_probe = 0.0
        self.room_backoff = BiliPollBackoff(min_interval_sec=10, max_interval_sec=120)

    def headers(self, body: bytes) -> dict[str, str]:
        headers = {"Content-Type": "application/json"}
        if self.signing_secret:
            headers["X-Ling-Signature"] = "sha256=" + hmac.digest(
                self.signing_secret, body, "sha256",
            ).hex()
        return headers

    def submit(self, kind: str, message: Any) -> None:
        if kind == "comment" and getattr(message, "is_mirror", False):
            return
        event = event_from_message(kind, message)
        if not self.session_id or event["room_id"] != self.room_id:
            self.not_queued += 1
            return
        if kind in PLATFORM_EVENTS:
            self.platform = (event, self.session_id)
            return
        if self.queue.full():
            self.queue.get_nowait()
            self.queue.task_done()
            self.discarded += 1
        self.queue.put_nowait((event, self.session_id, False))

    def _forget_assignment(self) -> None:
        self.session_id = None
        self.platform = None
        while not self.queue.empty():
            self.queue.get_nowait()
            self.queue.task_done()
            self.discarded += 1

    async def _drain(self) -> None:
        problem = None
        # One attempt per queued event per confirmed assignment. A repeatedly
        # rejected item yields to its peers. Stop on a general outage.
        for _ in range(min(16, self.queue.qsize())):
            item, assigned, retry = self.queue.get_nowait()
            self.queue.task_done()
            if (
                assigned != self.session_id or item["room_id"] != self.room_id
                or not within_event_window(datetime.fromisoformat(item["occurred_at"]), datetime.now(UTC))
            ):
                self.discarded += 1
                continue
            try:
                status = await self._post(item, assigned)
            except (httpx.HTTPError, ValueError, KeyError, TypeError) as exc:
                code = exc.response.status_code if isinstance(exc, httpx.HTTPStatusError) else None
                if code and code < 500 and code not in (408, 429):
                    self.discarded += 1
                    raise
                self.unconfirmed += 1
                if self.queue.full():
                    self.discarded += 1
                else:
                    self.queue.put_nowait((item, assigned, True))
                if not retry or problem or code == 429 or isinstance(exc, httpx.ConnectError):
                    raise
                problem = exc
                continue
            if status not in ("accepted", "duplicate"):
                self.discarded += 1
                if status in ("other_session", "no_session"):
                    self._forget_assignment()
                    return
        if problem:
            raise problem

    async def _post(self, event: dict, session_id: str) -> str:
        body = json.dumps({**event, "session_id": session_id}, ensure_ascii=False).encode()
        response = await self.http.post(f"{self.path}/events", content=body, headers=self.headers(body))
        response.raise_for_status()
        return response.json()["status"]

    async def room_status(self, room_id: str) -> dict | None:
        now = datetime.now(UTC)
        response = await self.room_http.get(ROOM_INFO, params={"room_id": room_id})
        if response.status_code == 429:
            delay = self.room_backoff.record_error(status_code=429)
            logger.warning("B 站房间查询被限流（HTTP 429），%g 秒后重试", delay)
            return None
        response.raise_for_status()
        body = response.json()
        if not isinstance(body, dict):
            logger.warning("B 站房间状态响应不是 JSON 对象")
            return None
        if self.room_backoff.is_rate_limit_error(body.get("code")):
            delay = self.room_backoff.record_error(body.get("code"))
            logger.warning("B 站房间查询被限流，%g 秒后重试", delay)
            return None
        if body.get("code") != 0:
            code = body.get("code")
            if type(code) is int and abs(code) < 10**7:
                logger.warning("B 站房间查询失败（错误码 %d）", code)
            else:
                logger.warning("B 站房间查询未返回有效状态码")
            return None
        data = body.get("data") or {}
        if not isinstance(data, dict) or str(data.get("room_id")) != room_id:
            logger.warning("B 站返回的房间号缺失或与配置不符")
            return None
        live = data.get("live_status")
        if type(live) is not int or live not in {0, 1, 2}:
            logger.warning("B 站没有返回有效的直播状态")
            return None
        self.room_backoff.record_success()
        return {
            "room_id": room_id, "kind": "live_start" if live == 1 else "live_end",
            "occurred_at": now.isoformat(), "event_id": f"room-status:{now.timestamp()}",
        }

    async def run(self) -> None:
        sent_platform: tuple[str, str] | None = None
        last_problem: str | None = None
        while True:
            step = "读取直播会话"
            try:
                response = await self.http.get(f"{self.path}/session", headers=self.headers(b""))
                response.raise_for_status()
                source = response.json()
                session_id, room_id = source["session_id"], source["room_id"]
                if (session_id, room_id) != (self.session_id, self.room_id):
                    self._forget_assignment()
                    if room_id != self.room_id:
                        self.next_probe = 0.0
                self.session_id, self.room_id = session_id, room_id
                step = "上报 B 站事件"
                if self.platform:
                    event, session_id = self.platform
                    key = (session_id, event["event_id"])
                    if (
                        session_id == self.session_id and event["room_id"] == self.room_id
                        and key != sent_platform
                        and within_event_window(datetime.fromisoformat(event["occurred_at"]), datetime.now(UTC))
                    ):
                        await self._post(event, session_id)
                        sent_platform = key
                if self.session_id is not None and self.room_id is not None and monotonic() >= self.next_probe:
                    try:
                        state = await self.room_status(self.room_id)
                    except (httpx.HTTPError, ValueError) as exc:
                        logger.warning("无法核对 B 站房间状态，%s", transport_problem(exc))
                    else:
                        if state:
                            await self._post(state, self.session_id)
                    finally:
                        self.next_probe = monotonic() + self.room_backoff.current_interval_sec
                await self._drain()
            except (httpx.HTTPError, ValueError, KeyError, TypeError) as exc:
                # Keep buffering against the last known assignment only. Every
                # new POST still requires a successful session GET on this pass.
                if isinstance(exc, httpx.HTTPStatusError) and exc.response.status_code in (401, 403, 404, 409):
                    self._forget_assignment()
                problem = f"{step}失败，{transport_problem(exc)}"
                if isinstance(exc, httpx.HTTPStatusError) and exc.response.status_code == 409:
                    problem = f"{step}失败，接入器已停用（HTTP 409）"
                if problem != last_problem:
                    logger.warning(
                        "%s；累计未确认 %d 次，未入队 %d 条，已丢弃 %d 条",
                        problem, self.unconfirmed, self.not_queued, self.discarded,
                    )
                last_problem = problem
            else:
                if last_problem:
                    logger.info(
                        "B 站事件上报恢复。累计未确认 %d 次，未入队 %d 条，已丢弃 %d 条",
                        self.unconfirmed, self.not_queued, self.discarded,
                    )
                last_problem = None
            await asyncio.sleep(0.5)


async def _run(args: argparse.Namespace) -> None:
    try:
        import blivedm
    except ImportError as exc:
        raise SystemExit("请先按直播接入文档安装 blivedm") from exc
    credentials = [
        os.environ.get("BILIBILI_ACCESS_KEY_ID", ""), os.environ.get("BILIBILI_ACCESS_KEY_SECRET", ""),
        os.environ.get("BILIBILI_APP_ID", ""), os.environ.get("BILIBILI_ANCHOR_CODE", ""),
    ]
    if not all(credentials):
        raise SystemExit("请设置 B 站开放平台应用凭据和主播身份码")
    platform_client = blivedm.OpenLiveClient(
        credentials[0], credentials[1], int(credentials[2]), credentials[3],
    )
    source_token = os.environ.get("LING_INGRESS_TOKEN")
    headers = {"Authorization": f"Bearer {source_token}"} if source_token else {}
    signing_secret = os.environ.get("LING_INGRESS_SIGNING_SECRET", "")
    async with (
        httpx.AsyncClient(base_url=args.server, headers=headers, timeout=5) as http,
        httpx.AsyncClient(timeout=3) as room_http,
    ):
        forwarder = Forwarder(http, room_http, args.instance, signing_secret=signing_secret)

        class Handler(blivedm.BaseHandler):
            def _on_open_live_danmaku(self, _client, message):
                forwarder.submit("comment", message)

            def _on_open_live_gift(self, _client, message):
                forwarder.submit("gift", message)

            def _on_open_live_like(self, _client, message):
                forwarder.submit("like", message)

            def _on_open_live_enter_room(self, _client, message):
                forwarder.submit("entrance", message)

            def _on_open_live_start_live(self, _client, message):
                forwarder.submit("live_start", message)

            def _on_open_live_end_live(self, _client, message):
                forwarder.submit("live_end", message)

        platform_client.set_handler(Handler())
        platform_client.start()
        try:
            async with asyncio.TaskGroup() as tasks:
                sender = tasks.create_task(forwarder.run())
                await platform_client.join()
                sender.cancel()
        finally:
            await platform_client.stop_and_close()


def main() -> None:
    parser = argparse.ArgumentParser(description="B 站开放平台弹幕采集")
    parser.add_argument("--server", required=True, help="Ling API 地址")
    parser.add_argument("--instance", required=True, help="已启用的 B 站接入器 ID")
    args = parser.parse_args()
    if re.fullmatch(r"[a-z0-9][a-z0-9_-]{0,15}", args.instance) is None:
        parser.error("接入器 ID 格式有误")
    logging.basicConfig(level=logging.INFO)
    logging.getLogger("httpx").setLevel(logging.WARNING)
    try:
        asyncio.run(_run(args))
    except KeyboardInterrupt:
        return


if __name__ == "__main__":
    main()
