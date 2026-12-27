"""Version-specific file receipts over an in-memory OneBot HTTP transport."""

import base64
import hashlib
import json
from datetime import UTC, datetime

import httpx
import pytest

from ling.capabilities.qq_catalog import row_for
from ling.infra.models import Message, MessageAttachment
from tests.integration.test_qq_snowluma_execution import (
    IMAGE,
    SOURCE,
    projected,
    witnessed,
)
from tests.integration.test_qq_snowluma_execution import (
    setup as setup,
)
from tests.integration.test_qq_snowluma_execution import (
    snow as snow,
)

BODY = b"synthetic-file"
SHA = hashlib.sha256(BODY).hexdigest()
UPLOAD = "qq_upload_file_stream"
READ = "qq_download_file_stream"
PICTURE = "qq_download_file_image_stream"
RECORD = "qq_download_file_record_stream"
SAVE = "qq_download_file"


def streaming(snow, monkeypatch):
    _, c, calls, res, _, _, _ = snow
    state = {"file": BODY}

    def handle(req):
        action = req.url.path[1:]
        p = json.loads(req.content)
        calls.append((action, p))
        if action not in [READ[3:], PICTURE[3:], RECORD[3:]]:
            data = res[action]
            return httpx.Response(
                200,
                json={"status": "ok", "retcode": 0, "data": data(p) if callable(data) else data},
            )
        assert set(p) == {"echo", "params"} and set(p["params"]) == {"file"} and p["echo"]
        content = state["file"]
        name = "hidden.txt"
        frames = [
            {
                "type": "stream",
                "data_type": "file_info",
                "file_size": len(content),
                "file_name": name,
                "chunk_size": 1024,
            },
            {
                "type": "stream",
                "data_type": "file_chunk",
                "index": 0,
                "size": len(content),
                "data": base64.b64encode(content).decode(),
            },
            {
                "type": "response",
                "data_type": "file_complete",
                "file_name": state.get("name", name),
                "total_chunks": 1,
                "total_bytes": len(content),
            },
        ]
        encoded = b"\r\n\r\n".join(
            json.dumps(
                {
                    "status": "ok",
                    "retcode": 0,
                    "echo": state.get("echo", p["echo"]),
                    "stream": "stream-action",
                    "data": x,
                }
            ).encode()
            for x in frames
        )
        return httpx.Response(200, content=encoded + b"\r\n\r\n")

    monkeypatch.setattr(c, "_http", httpx.AsyncClient(transport=httpx.MockTransport(handle)))
    return state


def upload_reply(snow, monkeypatch, state):
    _, c, _, res, *_ = snow

    async def fetch(url):
        assert url == IMAGE
        return BODY, "image/png"

    monkeypatch.setattr(c, "fetch_media", fetch)

    def respond(p):
        tag = p["stream_id"]
        base = {"stream_id": tag, "received_chunks": 1, "total_chunks": 1}
        if "chunk_data" in p:
            assert base64.b64decode(p["chunk_data"]) == BODY and p["expected_sha256"] == SHA
            assert p["chunk_index"] == 0 and p["file_retention"] == 600000
            state["path"] = "/fake/upload/11111/" + tag + "__" + p["filename"]
            if state.get("rotate"):
                res["get_login_info"] = {"user_id": "99999"}
            return base | {"status": "chunk_received", "type": "stream"} | state.get("part", {})
        assert p == {"stream_id": tag, "is_complete": True}
        return (
            base
            | {
                "type": "response",
                "status": "file_complete",
                "file_name": "ling_" + tag + ".bin",
                "file_size": len(BODY),
                "file_path": state["path"],
                "sha256": SHA,
            }
            | state.get("final", {})
        )

    res["upload_file_stream"] = respond


async def test_verified_upload_and_download_use_same_bound_bytes(snow, monkeypatch):
    run, c, calls, _, w, _, tx = snow
    await witnessed(snow)
    names = (UPLOAD, READ, PICTURE, RECORD, SAVE)
    assert set(await projected(c, w, *names)) == set(names)
    assert all(row_for(a)["requires_confirmation"] for a in (UPLOAD, SAVE))
    state = streaming(snow, monkeypatch)
    upload_reply(snow, monkeypatch, state)
    args = {"resource_ref": SOURCE}
    assert (await run(UPLOAD, args | {"filename": "path"}))["status"] == "denied"
    r = await run(UPLOAD, args)
    assert r["status"] == "succeeded" and r["data"]["content_sha256"] == SHA
    assert state["path"] not in str(r)
    assert len([1 for a, _ in calls if a == "upload_file_stream"]) == 2
    read = {"file_ref": r["data"]["file_ref"]}
    for method in (RECORD, PICTURE):
        assert (await run(method, read))["status"] == "denied"
    ok = await run(READ, read)
    assert ok["status"] == "observed" and ok["data"] == {
        "file_size": len(BODY),
        "content_sha256": SHA,
    }
    assert [p["params"]["file"] for a, p in calls if a == "download_file_stream"] == [state["path"]]
    state["file"] = b"X" * len(BODY)
    assert (await run(READ, read))["status"] == "unknown"
    async with tx() as db:
        (await db.get(Message, SOURCE)).retracted_at = datetime.now(UTC)
    assert (await run(READ, read))["status"] == "denied"
    assert len([1 for a, _ in calls if a == "download_file_stream"]) == 2
    await c._http.aclose()


async def test_upload_requires_complete_account_receipt_and_no_automatic_resend(snow, monkeypatch):
    run, _, calls, *_ = snow
    await witnessed(snow)
    state = {}
    upload_reply(snow, monkeypatch, state)
    args = {"resource_ref": SOURCE}
    for bad in (
        {"part": {"received_chunks": False}},
        {"final": {"sha256": "0" * 64}},
        {"final": {"file_path": "/fake/upload/22222/file.bin"}},
        {"final": {"file_size": False}},
    ):
        state.clear()
        state.update(bad)
        before = len(calls)
        r = await run(UPLOAD, args)
        assert r["status"] == "unknown" and "file_ref" not in str(r)
        assert len([a for a, _ in calls[before:] if a == "upload_file_stream"]) == (
            1 if "part" in bad else 2
        )
    state.clear()
    state.update(rotate=True)
    before = len(calls)
    assert (await run(UPLOAD, args))["status"] in {"denied", "unknown"}
    assert len([a for a, _ in calls[before:] if a == "upload_file_stream"]) == 1


@pytest.mark.parametrize(
    "kind,method,other", [("image", PICTURE, RECORD), ("audio", RECORD, PICTURE)]
)
async def test_original_media_stream_checks_kind_ordinal_and_every_echo(
    snow, monkeypatch, kind, method, other
):
    run, c, calls, _, _, _, tx = snow
    await witnessed(snow)
    async with tx() as db:
        a = await db.get(MessageAttachment, "example")
        a.kind = kind
    state = streaming(snow, monkeypatch)
    args = {"file_ref": SOURCE}
    assert (await run(other, args))["status"] == "denied"
    for bad in (
        {"ordinal": 1},
        {"file": "file:///tmp/no"},
        {"file_id": "not-authorized"},
        {"chunk_size": 100},
    ):
        assert (await run(method, args | bad))["status"] == "denied"
    assert not any(a.startswith("download_file") for a, _ in calls)
    for action in (method, READ):
        r = await run(action, args | {"ordinal": 0})
        assert r["status"] == "observed" and r["data"]["content_sha256"] == SHA
        assert IMAGE not in str(r) and "hidden.txt" not in str(r)
    state["name"] = "wrong.txt"
    assert (await run(method, args))["status"] == "failed"
    state.pop("name")
    state["echo"] = "wrong"
    assert (await run(method, args))["status"] == "failed"
    await c._http.aclose()


async def test_save_uses_new_name_and_fixed_platform_directory(snow):
    run, _, calls, res, *_ = snow
    await witnessed(snow)
    args = {"resource_ref": SOURCE}
    for bad in (
        {"name": "overwrite.txt"},
        {"headers": {}},
        {"url": "https://example.org"},
        {"base64": "YQ=="},
    ):
        assert (await run(SAVE, args | bad))["status"] == "denied"
    res["download_file"] = lambda p: {"file": "C:\\bot\\data\\downloads\\" + p["name"]}
    ok = await run(SAVE, args)
    assert ok["status"] == "submitted" and "downloads" not in str(ok)
    assert ("download_file", {"url": IMAGE, "name": ok["data"]["file_name"]}) in calls
    res["download_file"] = lambda p: {"file": "/wrong/" + p["name"]}
    assert (await run(SAVE, args))["status"] == "unknown"
