"""Offline playback response validation and real presentation timestamps."""

import shutil
import subprocess

import httpx
import pytest

from ling.domains.media import video
from ling.domains.world import bili_video
from ling.domains.world.bili_video import BiliVideoError, VideoRef
from tests.unit.test_bili_video import _BV, _api, _BiliMock

PLAY = "/x/player/wbi/playurl"


@pytest.mark.parametrize("url", [
    "https://bilivideo.com.example.org/clip.mp4", "https://example.org/clip.mp4",
    "https://media.bilivideo.com@localhost/clip.mp4", "https://a.bilivideo.com:4242/clip.mp4",
    "https://a.bilivideo.com/clip.mp4",
])
async def test_anonymous_part_never_follows_untrusted_hosts_or_redirects(url, monkeypatch):
    monkeypatch.setattr(bili_video, "_wbi_cache", None)
    mock = _BiliMock()
    mock.responses[PLAY] = _api({"durl": [{"url": url}]})
    mock.responses["/clip.mp4"] = httpx.Response(302, headers={"Location": "https://example.org/next"})
    async with mock.client as client:
        with pytest.raises(BiliVideoError):
            await client.public_mp4(VideoRef(bvid=_BV))
    reached = [r for r in mock.requests if r.url.path == "/clip.mp4"]
    assert len(reached) == int(url == "https://a.bilivideo.com/clip.mp4")


async def test_real_part_identity_and_mp4_download(monkeypatch):
    monkeypatch.setattr(bili_video, "_wbi_cache", None)
    mock = _BiliMock()
    mock.responses[PLAY] = _api({"durl": [{"url": "http://edge.bilivideo.com/clip.mp4?expires=1"}]})
    mock.responses["/clip.mp4"] = httpx.Response(200, content=b"1234ftypfixture")
    async with mock.client as client:
        part, data = await client.public_mp4(VideoRef(bvid=_BV, page=2))
        assert part.cid == 202 and data == b"1234ftypfixture"
    assert mock.requests[-2].url.params["cid"] == "202"
    assert str(mock.requests[-1].url) == "https://edge.bilivideo.com/clip.mp4?expires=1"
    assert all("cookie" not in r.headers for r in mock.requests)


@pytest.mark.skipif(not video.ffmpeg_available(), reason="需 ffmpeg")
async def test_mp4_samples_have_actual_pts_and_invalid_duration_is_not_evidence(tmp_path):
    clip = tmp_path / "clip.mp4"
    subprocess.run([
        shutil.which("ffmpeg"), "-loglevel", "error", "-f", "lavfi", "-i",
        "color=red:s=96x64:d=12", "-c:v", "mpeg4", str(clip),
    ], check=True)
    sample = await video.extract_frames(clip.read_bytes(), mp4_duration=12)
    assert sample.positions_ms == tuple(range(0, 12000, 2000))
    assert sample.count == len(sample.positions_ms)
    assert all(frame.startswith(b"\xff\xd8") for frame in sample.frames)

    with pytest.raises(video.VideoReadError, match="时长"):
        await video.extract_frames(clip.read_bytes(), mp4_duration=0)
