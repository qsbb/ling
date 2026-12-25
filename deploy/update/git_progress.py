"""Temporary same-origin, read-only progress while the Compose API is stopped."""

from __future__ import annotations

import hmac
import json
import threading
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

from ling.updates import git_channel, protocol


def handler(task: str, phase: Callable[[], str]) -> type[BaseHTTPRequestHandler]:
    class Status(BaseHTTPRequestHandler):
        def setup(self) -> None:
            self.request.settimeout(3)
            super().setup()

        def log_message(self, *args: object) -> None:
            pass

        def do_GET(self) -> None:
            stage = phase()
            supplied = self.headers.get("X-Ling-Task", "")
            if (
                self.path == "/v1/version/git-update-progress"
                and (stage in git_channel.MAINTENANCE or stage == "maintenance")
                and protocol.is_request_id(supplied)
                and hmac.compare_digest(supplied, task)
            ):
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                body = json.dumps({"stage": stage}).encode()
            else:
                self.send_response(503)
                self.send_header("Content-Type", "text/plain; charset=utf-8")
                self.send_header("Retry-After", "3")
                body = "Ling 正在维护，请稍后刷新。".encode()
            self.send_header("Cache-Control", "no-store")
            self.send_header("X-Content-Type-Options", "nosniff")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

    return Status


@contextmanager
def progress(bind: tuple[str, int] | None, task: str, phase: Callable[[], str]) -> Iterator[None]:
    if not bind:
        yield
        return
    with ThreadingHTTPServer(bind, handler(task, phase)) as server:
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        try:
            yield
        finally:
            server.shutdown()
            thread.join()
