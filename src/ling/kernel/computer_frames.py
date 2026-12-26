"""One bounded PNG in flight. Never publish a frame until its observation arrives."""

from __future__ import annotations

from dataclasses import dataclass, field

from ling.contracts import computer_use as c
from ling.domains.desktop.execution import require


@dataclass(slots=True, repr=False)
class Inbox:
    maximum: int
    released: str = ""
    frame_id: str = ""
    total: int = 0
    data: bytearray = field(default_factory=bytearray)

    def clear(self) -> None:
        self.frame_id, self.total = "", 0
        self.data.clear()

    def release(self, watch_id: str) -> None:
        # Control messages can overtake remaining bytes in the application.
        self.released = watch_id
        self.clear()

    def add(self, watch: c.Watch | None, block: bytes) -> c.FrameReady | None:
        # watch LF frame LF total:u32 offset:u32 content. Only the last block may be short.
        require(0 < len(block) <= c.FRAME_BLOCK + 2 * 65 + 8)
        tag, name, packet = block.split(b"\n", 2)
        require(1 <= len(tag) <= 64 and 1 <= len(name) <= 64 and len(packet) > 8)
        if tag == self.released.encode():
            return None
        require(watch and watch.pixels and not watch.local_frame and tag == watch.watch_id.encode())
        assert watch is not None
        total = int.from_bytes(packet[:4], "big")
        offset = int.from_bytes(packet[4:8], "big")
        require(0 < total <= self.maximum and offset == len(self.data))
        require(len(packet) - 8 == min(c.FRAME_BLOCK, total - offset))
        ack = c.FrameReady(
            type="frame_ready",
            epoch=watch.epoch,
            watch_id=watch.watch_id,
            frame_id=name.decode("ascii"),
        )
        if self.data:
            require(total == self.total and self.frame_id == ack.frame_id)
        else:
            self.frame_id, self.total = ack.frame_id, total
        self.data.extend(packet[8:])
        return ack if len(self.data) == self.total else None

    def consume(self, obs: c.Observation) -> bytes | None:
        if obs.issue and not obs.frame:
            self.clear()
            return None
        if not obs.frame or obs.frame.local:
            require(not self.data)
            return None
        require(
            obs.frame.frame_id == self.frame_id
            and obs.frame.byte_length == len(self.data) == self.total
        )
        wire = self.frame_id.encode() + b"\n" + self.data
        self.clear()
        return wire
