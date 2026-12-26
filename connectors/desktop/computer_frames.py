"""Interruptible image upload. No further read or input is authorized by an acknowledgement."""

from __future__ import annotations

import asyncio
from collections.abc import Iterator
from time import monotonic

from ling.contracts import computer_use as c


class Upload:
    """The server buffers the PNG and can use it only after a final, live observation."""

    def __init__(self, obs: c.Observation, wire: bytes):
        if not obs.frame or obs.frame.local:
            raise ValueError("缺少本次画面")
        name, sep, _ = wire[:65].partition(b"\n")
        if (
            not sep
            or name != obs.frame.frame_id.encode()
            or len(wire) != len(name) + 1 + obs.frame.byte_length
        ):
            raise ValueError("图像与观察不匹配")
        self.obs = obs
        self.data = memoryview(wire)[len(name) + 1 :]
        self.ready = asyncio.Event()
        self.sent = False

    def blocks(self) -> Iterator[bytes]:
        assert self.obs.frame
        header = (
            self.obs.watch_id.encode()
            + b"\n"
            + self.obs.frame.frame_id.encode()
            + b"\n"
            + len(self.data).to_bytes(4, "big")
        )
        for offset in range(0, len(self.data), c.FRAME_BLOCK):
            part = self.data[offset : offset + c.FRAME_BLOCK]
            yield header + offset.to_bytes(4, "big") + part

    def confirm(self, msg: c.FrameReady) -> None:
        if (
            not self.sent
            or self.ready.is_set()
            or not self.obs.frame
            or msg.epoch != self.obs.epoch
            or msg.watch_id != self.obs.watch_id
            or msg.frame_id != self.obs.frame.frame_id
        ):
            raise ValueError("确认的画面不匹配")
        self.ready.set()

    async def send(self, ws, computer) -> c.Observation | None:
        total = len(self.data)
        for index, part in enumerate(self.blocks(), 1):
            if not computer.valid(float("inf")):
                return self.expired(computer)
            # Mark before awaiting: the reply can arrive while the final write drains.
            self.sent = index * c.FRAME_BLOCK >= total
            await ws.send(part)
            # A socket with room in its write buffer need not yield to its reader.
            await asyncio.sleep(0)
        while not self.ready.is_set() and not computer.stop.is_set():
            remaining = computer.deadline - monotonic()
            if remaining <= 0:
                return self.expired(computer)
            try:
                await asyncio.wait_for(self.ready.wait(), remaining)
            except TimeoutError:
                # A pulse may have renewed this exact watch in the meantime.
                continue
        return self.obs if computer.valid(float("inf")) else self.expired(computer)

    def expired(self, computer) -> c.Observation | None:
        if computer.stop.is_set() or computer.surface.taken():
            return None
        # No late commit. Let the server release the buffer and continue with other work.
        return self.obs.model_copy(
            update={
                "targets": [],
                "frame": None,
                "artifact": None,
                "output_ref": None,
                "check_result": "",
                "issue": "timeout" if computer.surface.available() else "unavailable",
            }
        )
