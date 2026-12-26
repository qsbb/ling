"""Observe an explicit export and its source without equating a file with task success."""

from __future__ import annotations

import hashlib
import io
import json
import math
import struct
from collections.abc import Iterator
from contextlib import contextmanager
from pathlib import Path
from typing import Any

from PIL import Image

from connectors.desktop.computer_files import Selection, Snapshot
from connectors.desktop.computer_surface import OutputSlot, ref
from connectors.desktop.computer_versions import Project
from ling.contracts import computer_use as c

_INVALID = (
    OSError,
    ValueError,
    SyntaxError,
    RecursionError,
    OverflowError,
    struct.error,
    Image.DecompressionBombError,
)


def _object(pairs: list[tuple[str, Any]]) -> dict:
    result = dict(pairs)
    if len(result) != len(pairs):
        raise ValueError("重复的字段")
    return result


def _finite(text: str) -> float:
    value = float(text)
    if not math.isfinite(value):
        raise ValueError("非有限数字")
    return value


@contextmanager
def _png(data: bytes) -> Iterator[Image.Image]:
    if not data.endswith(b"\x00\x00\x00\x00IEND\xaeB\x60\x82"):
        raise ValueError
    with Image.open(io.BytesIO(data), formats=("PNG",)) as image:
        if image.width * image.height > c.MAX_PIXELS or getattr(image, "is_animated", False):
            raise ValueError
        image.verify()
    with Image.open(io.BytesIO(data), formats=("PNG",)) as image:
        image.load()
        yield image


def readable(data: bytes, fmt: c.OutputFormat) -> bool:
    """Parse only the declared format. No application launch, macros or external references."""
    if not data:
        return False
    try:
        if fmt == "png":
            with _png(data):
                return True
        text = data.decode("utf-8-sig")
        if fmt == "json":
            json.loads(text, object_pairs_hook=_object, parse_float=_finite, parse_constant=_finite)
            return True
        return fmt == "text" and "\x00" not in text and bool(text.strip())
    except _INVALID:
        return False


class Region:
    """Compare decoded PNG samples, not file encoding. Only the verdict goes on the wire."""

    def __init__(self, area: c.Crop, source: Selection, baseline: Snapshot):
        if baseline.size > c.MAX_BYTES:
            raise ValueError("原图超出区域核对范围")
        self.box = (area.x, area.y, area.x + area.width, area.y + area.height)
        with source.open() as (file, version):
            data = file.read(c.MAX_BYTES + 1)
            if version != baseline or hashlib.sha256(data).digest() != version.digest:
                raise ValueError("原图已变化")
        try:
            with _png(data) as image:
                self.size = image.size
                if not self._supported(image, data):
                    raise ValueError
                if self.box[2] > image.width or self.box[3] > image.height:
                    raise ValueError
                self.inside, self.outside = self._samples(image)
        except _INVALID:
            raise ValueError("请在未旋转的 8 位或更低位深 PNG 原图范围内指定区域") from None

    @staticmethod
    def _supported(image: Image.Image, data: bytes) -> bool:
        # IHDR bit depth. Avoid accepting differences lost in a 16-to-8 bit conversion.
        return data[24] <= 8 and image.getexif().get(274, 1) == 1

    def _samples(self, image: Image.Image) -> tuple[bytes, bytes]:
        with image.convert("RGBA") as rgba:
            # A change to RGB behind zero alpha cannot count as a new mark.
            inside = hashlib.sha256(rgba.crop(self.box).convert("RGBa").tobytes()).digest()
            rgba.paste((0, 0, 0, 0), self.box)
            return inside, hashlib.sha256(rgba.tobytes()).digest()

    def compare(self, data: bytes) -> c.RegionResult:
        with _png(data) as image:
            if not self._supported(image, data):
                return "unsupported"
            if image.size != self.size:
                return "resized"
            inside, outside = self._samples(image)
            if outside != self.outside:
                return "outside"
            return "matches" if inside != self.inside else "unchanged"


class ArtifactWitness(OutputSlot):
    """One local output slot. Only a witnessed absence permits a subsequent new file."""

    def __init__(
        self, original: Path, output: Path, fmt: c.OutputFormat, *, area: c.Crop | None = None
    ):
        if area and fmt != "png":
            raise ValueError("仅支持核对 PNG 改动区域")
        self.source = Selection(original)
        self.baseline = self.source.snapshot()
        self.target = Selection(output)
        if self.target.metadata() is not None or self.source.ref == self.target.ref:
            raise ValueError("请指定独立、尚不存在的输出文件")
        self.format = fmt
        self.region = Region(area, self.source, self.baseline) if area else None
        self.verdict: c.RegionResult | None = None
        self.output_ref = self.target.ref
        super().__init__()
        self.observed = False
        self.changed = False
        self.version: Snapshot | None = None
        self.version_ref: str | None = None
        self.project: Project | None = None
        self.base: c.ProjectBase | None = None

    def track(self, folder: Path, base: int | None = None) -> c.ProjectBase:
        if self.run is not None or self.project is not None:
            raise ValueError("请在本次共享前选择本机版本库")
        project = Project(folder, create=base is None)
        project.outside(self.target)
        number = project.start(self.source, self.baseline, base=base)
        self.project = project
        self.base = c.ProjectBase(project_ref=project.id, base=number)
        return self.base

    def _output(self, run: str) -> str:
        meta = self.target.metadata()
        if meta is None:
            if self.observed:
                return "removed"
            self.run = run
            return "missing"
        self.observed = True
        if self.run != run:
            return "occupied"
        if meta.st_size > c.MAX_BYTES:
            return "limit"
        with self.target.open() as (file, version):
            if version.identity == self.baseline.identity:
                return "occupied"
            if version.size > c.MAX_BYTES:
                return "limit"
            data = file.read(c.MAX_BYTES + 1)
            if len(data) != version.size or hashlib.sha256(data).digest() != version.digest:
                return "unavailable"
            if self.region:
                try:
                    self.verdict = self.region.compare(data)
                except _INVALID:
                    return "incomplete"
            elif not readable(data, self.format):
                return "incomplete"
        if self.version != version:
            self.version = version
            self.version_ref = ref()
        return "ready"

    def read(self, run: str, keep_version: str | None = None) -> c.ArtifactRead:
        saved = None
        output = "unavailable"
        original = "unavailable"
        self.verdict = None
        occupied = self.reserved_for_other(run) or (self.observed and self.run != run)
        try:
            with self.source.open() as (_, version):
                self.changed |= version != self.baseline
                try:
                    output = "occupied" if occupied else self._output(run)
                    if (
                        output == "ready"
                        and (not self.region or self.verdict == "matches")
                        and not self.changed
                        and keep_version
                        and keep_version == self.version_ref
                        and self.version
                        and self.project
                        and self.base
                    ):
                        try:
                            number, separate = self.project.save(
                                self.base.base,
                                self.baseline,
                                self.target,
                                self.version,
                                keep_version,
                            )
                            saved = c.SavedVersion(
                                **self.base.model_dump(), number=number, separate=separate
                            )
                        except (ValueError, OSError):
                            # A verified output remains readable even if local retention failed.
                            saved = None
                except (ValueError, OSError):
                    output = "unavailable"
            original = "changed" if self.changed else "same"
        except (ValueError, OSError):
            pass
        if output != "ready" and not occupied:
            self.version = None
            self.version_ref = None
        return c.ArtifactRead.model_validate(
            dict(
                original=original,
                output=output,
                version_ref=self.version_ref if output == "ready" else None,
                region=self.verdict if original == "same" and output == "ready" else None,
                saved=saved if original == "same" and output == "ready" else None,
            )
        )
