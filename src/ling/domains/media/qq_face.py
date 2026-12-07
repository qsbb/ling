"""Display QQ's public native face artwork, never a conversation attachment fetch."""

from __future__ import annotations

import asyncio
import json
import struct
import zlib
from functools import lru_cache
from io import BytesIO
from pathlib import Path
from zipfile import BadZipFile, ZipFile

import httpx

# Factual numeric QQ ID → Tencent archive versions. The QFace index was only
# used when constructing this catalogue; no QFace code, images or runtime call.
_PUBLIC_ARCHIVES = "https://wa.qq.com/qgif-web-permanent/sysemoji/v1/singleres"
_ZIP_LIMIT = 3 * 1024 * 1024
_IMAGE_LIMIT = 2 * 1024 * 1024
_PNG_HEADER = b"\x89PNG\r\n\x1a\n\x00\x00\x00\rIHDR"


@lru_cache(maxsize=1)
def _versions() -> dict[str, list[int | None]]:
    file = Path(__file__).with_name("qq_face_catalog.json")
    return json.loads(file.read_text(encoding="utf-8"))["faces"]


def _extract_image(archive: bytes, member: str) -> bytes | None:
    """Use the exact native member, not a similarly named sprite or Lottie code."""
    try:
        with ZipFile(BytesIO(archive)) as contents:
            info = contents.getinfo(member)
            if info.file_size > _IMAGE_LIMIT:
                return None
            with contents.open(info) as stream:
                png = stream.read(_IMAGE_LIMIT + 1)
    except (BadZipFile, EOFError, KeyError, NotImplementedError, RuntimeError, zlib.error):
        return None
    if not (24 <= len(png) <= _IMAGE_LIMIT and png.startswith(_PNG_HEADER)):
        return None
    width, height = struct.unpack(">II", png[16:24])
    return png if 1 <= width <= 512 and 1 <= height <= 512 else None


async def _read_archive(client: httpx.AsyncClient, url: str) -> bytes | None:
    try:
        async with asyncio.timeout(4), client.stream("GET", url) as response:
            if response.status_code != 200:
                return None
            raw = bytearray()
            async for chunk in response.aiter_bytes(64 * 1024):
                raw.extend(chunk)
                if len(raw) > _ZIP_LIMIT:
                    return None
            return bytes(raw)
    except (TimeoutError, httpx.HTTPError):
        return None


async def qq_face_image(face_id: str) -> bytes | None:
    versions = _versions().get(face_id)
    if versions is None:
        return None
    base, advanced = versions
    # This is an anonymous public image fetch. No caller headers, cookies,
    # account, message ID or window ref, and no redirect to another host.
    async with httpx.AsyncClient(timeout=3, follow_redirects=False, trust_env=False) as client:
        for version, variant, directory in ((advanced, "adv", "apng"), (base, "base", "png")):
            if version is None:
                continue
            archive = await _read_archive(client, f"{_PUBLIC_ARCHIVES}/{face_id}_{variant}_{version}.zip")
            if archive is not None:
                image = _extract_image(archive, f"{face_id}/{directory}/{face_id}.png")
                if image is not None:
                    return image
    return None
