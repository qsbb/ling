from __future__ import annotations

import struct
import zlib
from io import BytesIO
from zipfile import ZipFile

import pytest

from ling.domains.media import qq_face

pytestmark = pytest.mark.w0_web


def _png(*, animated: bool = False) -> bytes:
    def chunk(kind: bytes, data: bytes) -> bytes:
        return struct.pack(">I", len(data)) + kind + data + struct.pack(">I", zlib.crc32(kind + data))

    head = b"\x89PNG\r\n\x1a\n" + chunk(b"IHDR", struct.pack(">IIBBBBB", 1, 1, 8, 6, 0, 0, 0))
    frame = chunk(b"IDAT", zlib.compress(b"\0\xff\0\xff\xff"))
    if animated:
        def control(seq: int) -> bytes:
            return chunk(b"fcTL", struct.pack(">IIIIIHHBB", seq, 1, 1, 0, 0, 1, 3, 0, 0))

        frame = (
            chunk(b"acTL", struct.pack(">II", 2, 0)) + control(0) + frame + control(1)
            + chunk(b"fdAT", struct.pack(">I", 2) + zlib.compress(b"\0\0\xff\0\xff"))
        )
    return head + frame + chunk(b"IEND", b"")


def _zip(member: str, value: bytes) -> bytes:
    result = BytesIO()
    with ZipFile(result, "w") as stream:
        stream.writestr(member, value)
    return result.getvalue()


async def test_qq_native_face_reads_only_the_public_exact_artwork(logged_in, monkeypatch):
    requests: list[str] = []
    png = _png()

    async def archive(client, url):
        requests.append(url)
        if url.endswith("/469_adv_1770110858.zip"):
            # Same ID but the wrong member. Do not display an adjacent or special animation.
            return _zip("469/apng/469_0.png", png)
        if url.endswith("/469_base_1770110858.zip"):
            return _zip("469/png/469.png", png)
        if url.endswith("/43_adv_1712825561.zip"):
            return _zip("43/apng/43.png", png)
        return None

    monkeypatch.setattr(qq_face, "_read_archive", archive)
    for face_id in ("43", "469"):
        response = await logged_in.client.get(f"/v1/media/qq-faces/{face_id}")
        assert response.status_code == 200
        assert response.content == png
        assert response.headers["content-type"] == "image/png"
        assert response.headers["x-content-type-options"] == "nosniff"
    assert [url.rsplit("/", 1)[-1] for url in requests] == [
        "43_adv_1712825561.zip", "469_adv_1770110858.zip", "469_base_1770110858.zip",
    ]
    assert all(url.startswith("https://wa.qq.com/qgif-web-permanent/") for url in requests)
    for face_id in ("138", "999999", "043", "%40wa.qq.com"):
        response = await logged_in.client.get(f"/v1/media/qq-faces/{face_id}")
        assert response.status_code == 404
    assert len(requests) == 3
    response = await logged_in.client.get("/v1/media/qq-faces/317")
    assert response.status_code == 404
    assert len(requests) == 5


async def test_native_animation_bytes_are_not_transcoded(monkeypatch):
    requested = []
    png = _png(animated=True)

    async def archive(_, url):
        requested.append(url)
        return _zip("317/apng/317.png", png)

    monkeypatch.setattr(qq_face, "_read_archive", archive)
    assert await qq_face.qq_face_image("317") == png
    assert len(requested) == 1 and "/317_adv_" in requested[0]
    assert qq_face._extract_image(b"not a ZIP", "317/apng/317.png") is None
    assert qq_face._extract_image(_zip("317/apng/317.png", b"<svg/>"), "317/apng/317.png") is None
