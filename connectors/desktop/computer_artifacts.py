"""Observe an explicit export and its source without equating a file with task success."""

from __future__ import annotations

import hashlib
import io
import json
import math
from pathlib import Path
from typing import Any

from PIL import Image

from connectors.desktop.computer_files import Selection, Snapshot
from connectors.desktop.computer_surface import ref
from ling.contracts import computer_use as c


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


def readable(data: bytes, fmt: c.OutputFormat) -> bool:
    """Parse only the declared format. No application launch, macros or external references."""
    if not data:
        return False
    try:
        if fmt == "png":
            if not data.endswith(b"\x00\x00\x00\x00IEND\xaeB\x60\x82"):
                return False
            with Image.open(io.BytesIO(data), formats=("PNG",)) as image:
                if image.width * image.height > c.MAX_PIXELS or getattr(
                    image, "is_animated", False
                ):
                    return False
                image.verify()
            with Image.open(io.BytesIO(data), formats=("PNG",)) as image:
                image.load()
            return True
        text = data.decode("utf-8-sig")
        if fmt == "json":
            json.loads(text, object_pairs_hook=_object, parse_float=_finite, parse_constant=_finite)
            return True
        return fmt == "text" and "\x00" not in text and bool(text.strip())
    except (
        OSError,
        ValueError,
        SyntaxError,
        RecursionError,
        OverflowError,
        Image.DecompressionBombError,
    ):
        return False


class ArtifactWitness:
    """One local output slot. Only a witnessed absence permits a subsequent new file."""

    def __init__(self, original: Path, output: Path, fmt: c.OutputFormat):
        self.source = Selection(original)
        self.baseline = self.source.snapshot()
        self.target = Selection(output)
        if self.target.metadata() is not None or self.source.ref == self.target.ref:
            raise ValueError("请指定独立、尚不存在的输出文件")
        self.format = fmt
        self.output_ref = self.target.ref
        self.run: str | None = None
        self.observed = False
        self.changed = False
        self.version: Snapshot | None = None
        self.version_ref: str | None = None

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
            if not readable(data, self.format):
                return "incomplete"
        if self.version != version:
            self.version = version
            self.version_ref = ref()
        return "ready"

    def read(self, run: str) -> c.ArtifactRead:
        output = "unavailable"
        original = "unavailable"
        try:
            with self.source.open() as (_, version):
                self.changed |= version != self.baseline
                try:
                    output = self._output(run)
                except (ValueError, OSError):
                    output = "unavailable"
            original = "changed" if self.changed else "same"
        except (ValueError, OSError):
            pass
        if output != "ready":
            self.version = None
            self.version_ref = None
        return c.ArtifactRead.model_validate(
            dict(original=original, output=output, version_ref=self.version_ref)
        )
