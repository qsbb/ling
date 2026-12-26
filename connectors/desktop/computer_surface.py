"""Window-local observation and input. The driver never gets an absolute screen point from Ling."""

from __future__ import annotations

import contextlib
import hashlib
import io
import math
import os
import stat
from collections.abc import Callable, Iterator
from dataclasses import dataclass, field
from itertools import pairwise
from pathlib import Path
from typing import Any, Protocol
from uuid import uuid4

from PIL import Image

from ling.contracts import computer_use as c


class Unavailable(Exception):
    def __init__(self, reason: str = "unavailable"):
        self.reason = reason


class NotCalled(Exception):
    """Raised only before the very first native input."""


class Partial(Exception):
    """A gesture was interrupted or the application accepted only part of the text."""


def ref() -> str:
    return uuid4().hex


def signature(*parts) -> str:
    value = hashlib.sha256()
    for part in parts:
        data = part if isinstance(part, bytes) else repr(part).encode()
        value.update(len(data).to_bytes(8, "big"))
        value.update(data)
    return value.hexdigest()


def segment(
    start: tuple[int, int], end: tuple[int, int], stride: int = 1
) -> Iterator[tuple[int, int]]:
    """Interpolate in physical pixels, excluding the already checked start."""
    x, y = start
    dx, dy = end[0] - x, end[1] - y
    steps = max(1, (max(abs(dx), abs(dy)) + stride - 1) // stride)
    for i in range(1, steps + 1):
        yield x + (dx * i + steps // 2) // steps, y + (dy * i + steps // 2) // steps


@dataclass(frozen=True)
class Projection:
    # Full window position in physical virtual desktop coordinates.
    left: int
    top: int
    width: int
    height: int
    # Source crop in full window pixels and exact dimensions sent to the model.
    region: tuple[int, int, int, int]
    sent: tuple[int, int]

    @property
    def area(self) -> c.Crop:
        x, y, w, h = self.region
        return c.Crop(x=x, y=y, width=w, height=h)

    def window_point(self, point: c.Point) -> tuple[int, int]:
        try:
            mapped = self.area.window_point(point, *self.sent)
        except ValueError as exc:
            raise NotCalled from exc
        return mapped.x, mapped.y

    def physical(self, point: c.Point) -> tuple[int, int]:
        x, y = self.window_point(point)
        return self.left + x, self.top + y

    def crop(self, rect: c.Crop) -> tuple[int, int, int, int]:
        if rect.x + rect.width > self.sent[0] or rect.y + rect.height > self.sent[1]:
            raise Unavailable("target_changed")
        x, y, w, h = self.region
        x0, y0 = rect.x * w // self.sent[0], rect.y * h // self.sent[1]
        x1 = math.ceil((rect.x + rect.width) * w / self.sent[0])
        y1 = math.ceil((rect.y + rect.height) * h / self.sent[1])
        return x + x0, y + y0, x1 - x0, y1 - y0


def encode(
    image: Image.Image, origin: tuple[int, int], region=None, max_bytes: int = c.MAX_BYTES
) -> tuple[Projection, bytes]:
    """Downsample before sending. A new local crop can use the original window resolution."""
    x, y, w, h = region or (0, 0, *image.size)
    if min(x, y) < 0 or min(w, h) <= 0 or x + w > image.width or y + h > image.height:
        raise Unavailable("target_changed")
    source = image.crop((x, y, x + w, y + h)).convert("RGB")
    source.info.clear()
    scale = min(1.0, math.sqrt(c.MAX_PIXELS / (w * h)))
    while True:
        size = (max(1, int(w * scale)), max(1, int(h * scale)))
        frame = source if size == (w, h) else source.resize(size, Image.Resampling.LANCZOS)
        out = io.BytesIO()
        frame.save(out, format="PNG", compress_level=2)
        if out.tell() <= max_bytes:
            return Projection(*origin, *image.size, (x, y, w, h), size), out.getvalue()
        if size == (1, 1):
            raise Unavailable("capture_failed")
        scale *= min(0.9, math.sqrt(max_bytes / out.tell()))


@dataclass
class Scene:
    document: str
    targets: list[c.Target]
    nodes: dict[str, Any] = field(default_factory=dict, repr=False)
    image: Image.Image | None = field(default=None, repr=False)
    origin: tuple[int, int] = (0, 0)
    projection: Projection | None = None
    truncated: bool = False
    check_result: str = ""
    surface_ref: str | None = None
    output_ref: str | None = None
    artifact: c.ArtifactRead | None = None
    # Keep input checks about a missing control tree separate from clipped text.
    clipped: bool = False

    def accepts_input(self, watch: c.Watch) -> bool:
        if watch.check == "artifact":
            return bool(
                self.artifact
                and self.artifact.original == "same"
                and self.artifact.output == "missing"
                and self.output_ref
            )
        return not self.check_result and self.artifact is None

    def target(self, key: str) -> c.Target:
        match = next((t for t in self.targets if t.target_ref == key), None)
        if not match:
            raise NotCalled
        return match

    def points(self, action: c.Click | c.Drag | c.Scroll) -> list[tuple[int, int]]:
        if not self.projection:
            raise NotCalled
        return [
            self.projection.physical(p)
            for p in (action.points if isinstance(action, c.Drag) else [action.point])
        ]

    def footprint(self, action: c.Click | c.Drag | c.Scroll) -> Iterator[tuple[int, int, int, int]]:
        """Sweep the sampled pixel and its context along each leg, not the whole canvas."""
        p = self.projection
        if not p:
            raise NotCalled
        points = [
            p.window_point(pt)
            for pt in (action.points if isinstance(action, c.Drag) else [action.point])
        ]
        rx = max(8, math.ceil(p.region[2] / p.sent[0]))
        ry = max(8, math.ceil(p.region[3] / p.sent[1]))
        prev = points[0]
        for start, end in pairwise(points if len(points) > 1 else points * 2):
            for x, y in segment(start, end, min(rx, ry)):
                yield (
                    max(0, min(prev[0], x) - rx),
                    max(0, min(prev[1], y) - ry),
                    min(p.width, max(prev[0], x) + rx + 1),
                    min(p.height, max(prev[1], y) + ry + 1),
                )
                prev = x, y

    def active_controls(self) -> tuple:
        return tuple(
            (t.target_ref, t.state_ref, tuple(t.actions)) for t in self.targets if t.actions
        )

    def dependency(self, action: c.Click | c.Drag | c.Scroll) -> str:
        """Version of one proposed gesture, measured at native resolution."""
        if self.image is None or not self.projection:
            raise NotCalled
        pixels = hashlib.sha256()
        for box in self.footprint(action):
            pixels.update(self.image.crop(box).tobytes())
        # A truncated control tree cannot rule out changes to an interactive target.
        if self.truncated:
            pixels.update(self.image.tobytes())
        return signature(
            self.document,
            self.surface_ref,
            self.output_ref,
            self.projection,
            self.truncated,
            self.active_controls(),
            pixels.digest(),
        )

    def pixel_change(self, fresh: Scene, action: c.Click | c.Drag | c.Scroll) -> bool | None:
        """Only compare the actual gesture in the same physical window geometry."""
        if (
            not self.image
            or not fresh.image
            or not self.projection
            or self.origin != fresh.origin
            or self.surface_ref != fresh.surface_ref
            or self.image.size != fresh.image.size
            or self.image.mode != fresh.image.mode
        ):
            return None
        for box in self.footprint(action):
            if self.image.crop(box).tobytes() != fresh.image.crop(box).tobytes():
                return True
        return False

    def unchanged(self, fresh: Scene, action: c.Action) -> bool:
        """Recheck the dependency of this input, not an unrelated status bar clock."""
        if (
            self.document != fresh.document
            or self.output_ref != fresh.output_ref
            or self.artifact != fresh.artifact
        ):
            return False
        if isinstance(action, c.Click | c.Drag | c.Scroll):
            if (
                not self.image
                or not fresh.image
                or self.truncated != fresh.truncated
                or self.active_controls() != fresh.active_controls()
                or (self.truncated and self.image.tobytes() != fresh.image.tobytes())
            ):
                return False
            return self.pixel_change(fresh, action) is False
        old, new = self.target(action.target_ref), fresh.target(action.target_ref)
        return old.state_ref == new.state_ref and action.kind in new.actions

    def stamp(self, geometry: object, data: bytes) -> str:
        return signature(
            self.document,
            geometry,
            data,
            self.surface_ref,
            self.output_ref,
            self.check_result,
            self.artifact,
            self.truncated,
            self.clipped,
            [
                (t.target_ref, t.state_ref, t.role, t.name, t.value, t.actions, t.focused)
                for t in self.targets
            ],
        )

    def wait_stamp(self, region: tuple[int, int, int, int] | None) -> str | None:
        """Compare a fresh native crop before PNG encoding. Keep no pixels or labels."""
        if self.image is None or self.image.mode != "RGB":
            return None
        x, y, width, height = region or (0, 0, *self.image.size)
        pixels = hashlib.sha256()
        # Avoid a second window-sized allocation for unscaled multi-monitor captures.
        rows = max(1, 1024 * 1024 // (3 * width))
        for top in range(y, y + height, rows):
            strip = self.image.crop((x, top, x + width, min(y + height, top + rows)))
            pixels.update(strip.tobytes())
        return self.stamp((self.origin, self.image.size, x, y, width, height), pixels.digest())

    def message(self, watch: c.Watch, seq: int, crop=None, *, repeated: str | None = None):
        frame = None
        data = b""
        if self.image is not None and watch.pixels and repeated is None:
            if watch.local_frame:
                if not self.projection or self.projection.region != crop:
                    raise Unavailable("target_changed")
            else:
                self.projection, data = encode(self.image, self.origin, crop)
            frame = c.Frame(
                frame_id=ref(),
                width=self.projection.sent[0],
                height=self.projection.sent[1],
                byte_length=len(data),
                local=watch.local_frame,
                format="png",
                # Approval can show window geometry without disclosing monitor positions.
                window=c.WindowRegion(
                    width=self.image.width, height=self.image.height, area=self.projection.area
                ),
            )
        fingerprint = repeated or self.stamp(self.projection, data)
        obs = c.Observation.model_validate(
            dict(
                type="observation",
                run_id=watch.run_id,
                run_revision=watch.run_revision,
                epoch=watch.epoch,
                watch_id=watch.watch_id,
                scope_ref=watch.scope_ref,
                capture_seq=seq,
                obs_id=ref(),
                scene_ref=fingerprint,
                surface_ref=self.surface_ref,
                output_ref=self.output_ref if watch.check in {"copy", "artifact"} else None,
                artifact=self.artifact,
                targets=[] if watch.local_frame or repeated else self.targets,
                unchanged=True if repeated else None,
                frame=frame,
                truncated=self.truncated or self.clipped,
                check_result=self.check_result,
            )
        )
        if len(obs.model_dump_json().encode()) > c.MAX_TEXT_FRAME:
            raise Unavailable("capture_failed")
        return obs, (frame.frame_id.encode() + b"\n" + data if frame and not frame.local else None)


class Surface(Protocol):
    scope: c.Scope

    def available(self) -> bool: ...
    def taken(self) -> bool: ...
    def monitor(self, current: Callable[[], bool] | None) -> None: ...
    def capture(self, watch: c.Watch) -> Scene: ...
    def execute(
        self, scene: Scene, action: c.Action, watch: c.Watch, allowed: Callable[[], bool]
    ) -> tuple[str, str]: ...


class OutputSlot:
    """An input can spawn a delayed export. A second run must not adopt that file."""

    def __init__(self):
        self.run: str | None = None
        self._reserved = False

    def reserved_for_other(self, run: str) -> bool:
        return self._reserved and self.run != run

    @contextlib.contextmanager
    def reserve(self, run: str):
        if self.run != run:
            raise NotCalled
        previous = self._reserved
        self._reserved = True
        try:
            yield
        except NotCalled:
            # Nothing entered the native driver this time. Preserve any earlier claim.
            self._reserved = previous
            raise


class CopyWitness(OutputSlot):
    """Only the operator can choose the exact local output. No remote path resolution."""

    def __init__(self, file: Path):
        if not file.is_absolute() or not file.name or os.path.lexists(file):
            raise ValueError("请选择尚不存在的副本文件")
        self.file = file.parent.resolve(strict=True) / file.name
        parent = self.file.parent.stat()
        self.directory = (parent.st_dev, parent.st_ino)
        self.output_ref = signature(self.directory, self.file.name.casefold())
        super().__init__()

    def read(self, run: str) -> str:
        if self.reserved_for_other(run):
            return "copy_exists"
        directory = self.file.parent.stat()
        if (directory.st_dev, directory.st_ino) != self.directory:
            raise Unavailable("target_changed")
        try:
            entry = self.file.lstat()
        except FileNotFoundError:
            self.run = run
            return ""
        if (
            self.run != run
            or not stat.S_ISREG(entry.st_mode)
            or getattr(entry, "st_file_attributes", 0) & stat.FILE_ATTRIBUTE_REPARSE_POINT
            or entry.st_size <= 0
            or entry.st_nlink != 1
        ):
            return "copy_exists"
        return "copy_created"
