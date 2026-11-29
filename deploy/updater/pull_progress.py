"""Observe Docker Compose pull events without exposing command output."""

from __future__ import annotations

import contextlib
import json
import os
import re
import selectors
import signal
import subprocess
import time
from collections.abc import Callable, Sequence
from dataclasses import dataclass
from typing import Any

PULL_STATES = {
    "Preparing": "waiting",
    "Waiting": "waiting",
    "Pulling fs layer": "waiting",
    "Downloading": "downloading",
    "Verifying Checksum": "verifying",
    "Download complete": "downloaded",
    "Extracting": "extracting",
    "Pull complete": "complete",
    "Already exists": "cached",
}
LAYERS_LIMIT = 128
MAX_BYTES = 2**53 - 1
_LAYER_ID = re.compile(r"(?:sha256:)?[0-9a-f]{12,64}", re.ASCII)
_RETRY = re.compile(r"Retrying(?: in [0-9]+(?:s| seconds?))?", re.ASCII)
_ORDER = ("retrying", "downloading", "extracting", "verifying", "waiting", "downloaded")
_TERMINAL = {"complete", "cached"}
_OUTPUT_LIMIT = 8192


def _byte_count(value: object) -> int | None:
    return value if type(value) is int and 0 <= value <= MAX_BYTES else None


@dataclass(frozen=True)
class Layer:
    number: int
    state: str
    current: int | None
    total: int | None


class PullProgress:
    def __init__(self, report: Callable[[dict[str, Any]], None]) -> None:
        self.report = report
        self.layers: dict[str, Layer] = {}

    def feed(self, line: bytes) -> None:
        try:
            event = json.loads(line)
        except (ValueError, UnicodeError, RecursionError):
            return
        if not isinstance(event, dict) or not event.get("parent_id"):
            return
        layer_id, text = event.get("id"), event.get("text")
        if not isinstance(layer_id, str) or _LAYER_ID.fullmatch(layer_id) is None:
            return
        if not isinstance(text, str) or len(text) > 64:
            return
        state = PULL_STATES.get(text)
        if state is None:
            if _RETRY.fullmatch(text) is None:
                return
            state = "retrying"
        previous = self.layers.get(layer_id)
        if previous is not None and previous.state in _TERMINAL:
            return
        if previous is None and len(self.layers) >= LAYERS_LIMIT:
            return
        current = _byte_count(event.get("current"))
        total = _byte_count(event.get("total")) or None
        if total is not None and "current" not in event:
            current = 0  # Compose JSON omits zero-valued byte counters.
        if total is not None and (current is None or current > total):
            total = None
        layer = Layer(previous.number if previous else len(self.layers) + 1, state, current, total)
        if previous == layer:
            return
        self.layers[layer_id] = layer
        self.report(self.snapshot())

    def snapshot(self) -> dict[str, Any]:
        layers = list(self.layers.values())
        active = next((layer for state in _ORDER for layer in layers if layer.state == state), None)
        return {
            "observed_layers": len(layers),
            "completed_layers": sum(layer.state == "complete" for layer in layers),
            "cached_layers": sum(layer.state == "cached" for layer in layers),
            "active_layer": None if active is None else {
                "number": active.number,
                "state": active.state,
                "current_bytes": active.current if active.state == "downloading" else None,
                "total_bytes": active.total if active.state == "downloading" else None,
            },
        }


class StreamingPull:
    """Runner compatible with publish.Context.run_checked for a single pull."""

    def __init__(self, publish: Any, logger: Any, progress: PullProgress) -> None:
        self.publish = publish
        self.logger = logger
        self.progress = progress

    def run(
        self, argv: Sequence[str], *, env: dict[str, str] | None, timeout: float,
    ) -> Any:
        self.logger.command(argv)
        try:
            proc = subprocess.Popen(
                argv, env=env, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                start_new_session=True,
            )
        except FileNotFoundError as error:
            return self.publish.Result(tuple(argv), 127, "", str(error))
        with proc:
            buffers: list[bytes] = [b"", b""]
            tails: list[bytes] = [b"", b""]
            deadline = time.monotonic() + timeout
            try:
                with selectors.DefaultSelector() as selector:
                    for index, pipe in enumerate((proc.stdout, proc.stderr)):
                        assert pipe is not None
                        selector.register(pipe, selectors.EVENT_READ, index)
                    while selector.get_map():
                        remaining = deadline - time.monotonic()
                        if remaining <= 0:
                            raise subprocess.TimeoutExpired(argv, timeout)
                        for key, _ in selector.select(remaining):
                            chunk = os.read(key.fd, _OUTPUT_LIMIT)
                            index = key.data
                            if not chunk:
                                selector.unregister(key.fileobj)
                                if buffers[index]:
                                    self.progress.feed(buffers[index])
                                continue
                            tails[index] = (tails[index] + chunk)[-_OUTPUT_LIMIT:]
                            *lines, partial = (buffers[index] + chunk).split(b"\n")
                            buffers[index] = partial[-_OUTPUT_LIMIT:]
                            for line in lines:
                                self.progress.feed(line)
                proc.wait(timeout=max(0, deadline - time.monotonic()))
            except subprocess.TimeoutExpired:
                self._stop(proc)
                stdout, stderr = (tail.decode(errors="replace") for tail in tails)
                return self.publish.Result(
                    tuple(argv), 124, stdout, stderr + f"\n超时（{timeout}s）", timed_out=True,
                )
            except BaseException:
                self._stop(proc)
                raise
        stdout, stderr = (tail.decode(errors="replace") for tail in tails)
        if proc.returncode != 0 and (stderr or stdout).strip():
            self.logger.emit(f"（rc={proc.returncode}）{self.publish.tail(stderr or stdout)}")
        return self.publish.Result(tuple(argv), proc.returncode, stdout, stderr)

    @staticmethod
    def _stop(proc: subprocess.Popen[bytes]) -> None:
        with contextlib.suppress(ProcessLookupError):
            os.killpg(proc.pid, signal.SIGKILL)
        proc.wait()
