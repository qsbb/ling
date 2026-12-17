"""Actual stdio processes. The peers implement framing only, no account or network."""

import asyncio
import os
import sys

import pytest

from ling.capabilities import agent_runners as runners
from ling.capabilities.agent_protocol import ProtocolError
from ling.ports.agent import AgentRequest

PEER = r"""
import json,sys
kind,mode=sys.argv[1:]
def read():
    return json.loads(input())
def send(**obj):
    print(json.dumps(obj),flush=True)
def call(method,value):
    o=read()
    assert o["method"]==method,o
    send(id=o["id"],result=value)
    return o.get("params",{})
def rpc(name,data):
    o=read()
    assert o["type"]==name
    send(id=o["id"],type="response",command=name,success=True,data=data)
    return o
if mode=="version":
    print("1.2.3")
    sys.exit()
if kind=="codex":
    call("initialize",{"userAgent":"fixture/1"})
    assert read()["method"]=="initialized"
    if mode=="probe":sys.exit()
    params=call("thread/start",{"thread":{"id":"root"},"model":"test","modelProvider":"other" if mode=="wrong" else "fixture","sandbox":{"type":"workspaceWrite"}})
    assert params["modelProvider"]=="fixture" and params["model"]=="test"
    if mode=="wrong":sys.exit()
    turn=call("turn/start",{"turn":{"id":"t"}})
    assert turn["threadId"]=="root" and "sample" in turn["input"][0]["text"]
    if mode=="lost":sys.exit()
    if mode=="hang":
        assert read()["method"]=="turn/interrupt"
        sys.exit()
    send(id=67,method="item/commandExecution/requestApproval")
    assert read()["result"]["decision"]=="decline"
    send(method="turn/completed",params={"threadId":"root","turn":{"id":"wrong","status":"completed"}})
    for _ in range(2):
        send(method="thread/tokenUsage/updated",params={"threadId":"root","turnId":"t","tokenUsage":{"total":{"totalTokens":5}}})
    send(method="item/completed",params={"threadId":"root","turnId":"t","item":{"type":"agentMessage","text":"report"}})
    send(method="turn/completed",params={"threadId":"root","turn":{"id":"t","status":mode}})
if kind=="dsh":
    call("initialize",{"serverInfo":{"name":"deepseek-harness-sdk-runtime","version":"1"}})
    if mode=="probe":
        call("shutdown",{})
        sys.exit()
    sid=call("session/prompt",{"messageId":"input"})["sessionId"]
    wait=read()
    assert wait["method"]=="session/wait" and wait["params"]["sessionId"]==sid
    if mode=="hang":
        assert read()["method"]=="shutdown"
        sys.exit()
    def emit(k,d):
        send(method="session.event",params={"sessionId":sid,"event":{"type":k,"data":d}})
    emit("agent/inbox/spliced",{"inserted":[{"id":"wrong" if mode=="stale" else "input"}]})
    emit("agent/inbox/spliced",{"removedCount":1,"inserted":[]})
    if mode=="child":
        send(method="subagent.started",params={})
    emit("assistant/message",{"usage":{"totalTokens":5},"message":{"source":{"provider":"fixture","model":"other" if mode=="wrong" else "test"},"content":[{"type":"text","text":"report"}]}})
    if mode!="idle":
        emit("turn/end",{"reason":{"kind":"completed"}})
    send(id=wait["id"],result={})
    if mode=="completed":call("shutdown",{})
if kind=="headless":
    assert "sample" in sys.stdin.read()
    send(type="session",sessionId="s")
    send(type="final",sessionId="s",reason={"kind":"completed"},text="report")
    sys.exit(1 if mode=="nonzero" else 0)
if kind=="pi":
    rpc("get_state",{"sessionId":"s","model":{"provider":"fixture","id":"other" if mode=="wrong" else "test"}})
    if mode=="wrong":sys.exit()
    if mode=="probe":sys.exit()
    rpc("prompt",{"disposition":mode if mode in ["handled","queued"] else "started"})
    if mode=="handled":sys.exit()
    send(type="agent_start")
    send(type="message_end",message={"role":"assistant","stopReason":"error","errorMessage":"issue"})
    send(type="agent_end")
    if mode=="lost":sys.exit()
    if mode=="hang":
        assert [read()["type"],read()["type"]]==["clear_queue","abort"]
        sys.exit()
    if mode!="failed":
        send(type="agent_start")
        send(type="message_end",message={"role":"assistant","stopReason":"stop","provider":"fixture","model":"test","usage":{"totalTokens":5},"content":[{"type":"text","text":"report"}]})
    send(type="agent_settled",aborted=mode=="aborted")
    if mode in ["completed","queued"]:rpc("get_state",{"sessionId":"s"})
"""


def install(monkeypatch, kind, mode, *, peer=PEER):
    spec = runners.Binding(
        image="example/worker@sha256:" + "1" * 64,
        model="test",
        provider="fixture",
        headless=kind == "headless",
    )
    monkeypatch.setattr(
        runners, "binding", lambda n: spec if n == ("dsh" if kind == "headless" else kind) else None
    )
    real = runners.spawn

    async def fake(args):
        assert "--network=none" in args and "--read-only" in args and "--pull=never" in args
        return await real(
            [sys.executable, "-I", "-c", peer, kind, "version" if "--version" in args else mode]
        )

    monkeypatch.setattr(runners, "spawn", fake)
    return spec


@pytest.mark.parametrize(
    "kind,mode,success",
    [
        ("codex", "wrong", False),
        ("pi", "wrong", False),
        ("dsh", "wrong", False),
        ("codex", "completed", True),
        ("codex", "interrupted", False),
        ("codex", "failed", False),
        ("codex", "lost", False),
        ("dsh", "completed", True),
        ("dsh", "idle", False),
        ("dsh", "child", False),
        ("dsh", "stale", False),
        ("headless", "completed", True),
        ("headless", "nonzero", False),
        ("pi", "completed", True),
        ("pi", "queued", True),
        ("pi", "aborted", False),
        ("pi", "handled", False),
        ("pi", "lost", False),
        ("pi", "failed", False),
    ],
)
async def test_native(monkeypatch, kind, mode, success):
    spec = install(monkeypatch, kind, mode)
    events = []

    async def log(*data):
        events.append(data)

    call = runners.execute(
        "dsh" if kind == "headless" else kind, spec, log, AgentRequest("job", "sample", "excerpt")
    )
    if success:
        result = await call
        assert result["report"] == "report"
        assert result["tokens"] == (None if kind == "headless" else 5)
        assert events[-1][0] in {"completed", "settled"}
    else:
        with pytest.raises(ProtocolError):
            await call


@pytest.mark.parametrize("kind", ["codex", "pi", "dsh"])
async def test_handshake(monkeypatch, kind):
    install(monkeypatch, kind, "probe")
    assert (await runners.probe(kind))["handshake"]


@pytest.mark.parametrize("kind", ["codex", "pi", "dsh"])
async def test_cancel(monkeypatch, kind):
    spec = install(monkeypatch, kind, "hang")
    active = asyncio.Event()

    async def log(*data):
        active.set()

    task = asyncio.create_task(
        runners.execute(kind, spec, log, AgentRequest("job", "sample", "excerpt"))
    )
    await asyncio.wait_for(active.wait(), 3)
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task


def test_only_regular_outputs(tmp_path):
    f = tmp_path / "result.txt"
    f.write_text("ok")
    assert runners.collect(tmp_path) == "ok"
    os.link(f, tmp_path / "extra")
    with pytest.raises(ProtocolError):
        runners.collect(tmp_path)
    f.unlink()
    f.symlink_to(tmp_path / "extra")
    with pytest.raises(OSError):
        runners.collect(tmp_path)


@pytest.mark.parametrize("kind", ["codex", "pi", "dsh"])
@pytest.mark.parametrize("finish", ["normal", "error", "probe_error"])
async def test_require_both_a_completed_reply_and_a_clean_exit(monkeypatch, kind, finish):
    peer = PEER
    if finish == "error":
        peer += "\nsys.exit(13)\n"
    if finish == "probe_error":
        peer = peer.replace("sys.exit()", "sys.exit(13)").replace(
            'print("1.2.3")\n    sys.exit(13)', 'print("1.2.3")\n    sys.exit()'
        )
    spec = install(
        monkeypatch, kind, "probe" if finish == "probe_error" else "completed", peer=peer
    )
    if finish == "probe_error":
        assert not (await runners.probe(kind))["available"]
        return
    observed = []

    async def log(*event):
        observed.append(event[0])

    call = runners.execute(kind, spec, log, AgentRequest("demo", "sample", "excerpt"))
    if finish == "error":
        with pytest.raises(ProtocolError):
            await call
    else:
        assert (await call)["report"] == "report"
    assert observed[-1] in {"completed", "settled"}


@pytest.mark.parametrize("value,ok", [("report", True), ("   ", False), ("", False)])
def test_present_output_cannot_be_overridden_by_a_claim(tmp_path, value, ok):
    assert runners.collect(tmp_path) == ""
    (tmp_path / "result.txt").write_text(value)
    if ok:
        assert runners.collect(tmp_path) == value
    else:
        with pytest.raises(ProtocolError):
            runners.collect(tmp_path)


@pytest.mark.parametrize(
    "version,acceptable",
    [
        ("codex-cli 1.2.3", True),
        ("1.10.0", True),
        ("0.3.0-rc.2", True),
        ("owner/path/account: do not return this", False),
        ("unrecognized", False),
    ],
)
async def test_probe_contains_only_the_observed_version_and_known_protocol(
    monkeypatch, version, acceptable
):
    peer = PEER.replace('print("1.2.3")', f"print({version!r})").replace(
        '{"userAgent":"fixture/1"}', '{"userAgent":"private_comment/1"}'
    )
    install(monkeypatch, "codex", "probe", peer=peer)
    result = await runners.probe("codex")
    assert "private_comment" not in str(result) and "owner/path" not in str(result)
    assert result["available"] == acceptable
    if acceptable:
        assert result["version"] == version
        assert result["handshake"] and result["protocol"] == "codex"


@pytest.mark.parametrize("kind", ["codex", "dsh", "headless", "pi"])
async def test_probe_never_passes_the_task_network_or_account(monkeypatch, tmp_path, kind):
    spec = install(monkeypatch, kind, "probe", peer=PEER.replace("fixture/1", "1.2.3"))
    secrets = tmp_path / "example.env"
    secrets.write_text("DUMMY=fixture\n")
    spec = spec.model_copy(update={"credentials": secrets, "network": "sample-egress"})
    monkeypatch.setattr(runners, "binding", lambda name: spec)
    spawn = runners.spawn
    launches = []

    async def capture(args):
        launches.append(args)
        return await spawn(args)

    monkeypatch.setattr(runners, "spawn", capture)
    data = await runners.probe("dsh" if kind == "headless" else kind)
    assert data["available"] and data["handshake"] == (kind != "headless")
    assert len(launches) == (1 if kind == "headless" else 2)
    for args in launches:
        assert "--network=none" in args
        assert "--env-file" not in args and str(secrets) not in args


@pytest.mark.parametrize("kind", ["codex", "dsh", "headless", "pi"])
@pytest.mark.parametrize("contents", ["only_message", "file", "identical", "only_file"])
async def test_native_output_keeps_the_read_back_file_separate_from_the_final_message(
    monkeypatch, kind, contents
):
    from pathlib import Path

    data = "车站表：首班 05:18" if contents != "identical" else "report"
    # The fake CLI is an actual stdio peer. Pass its synthetic file through
    # the same fixed work directory and collector as a normal successful run.
    peer = PEER.replace('"report"', '""') if contents == "only_file" else PEER
    spec = install(monkeypatch, kind, "completed", peer=peer)
    spawn = runners.spawn

    async def run(args):
        mount = next(a for a in args if a.startswith("--mount=type=bind,"))
        folder = Path(mount.split("src=", 1)[1].split(",dst=")[0])
        if contents != "only_message":
            (folder / "result.txt").write_text(data, encoding="utf-8")
        return await spawn(args)

    monkeypatch.setattr(runners, "spawn", run)

    async def emit(*args):
        pass

    result = await runners.execute(
        "dsh" if kind == "headless" else kind, spec, emit, AgentRequest("job", "sample", "text")
    )
    file = contents != "only_message"
    assert result["file"] is file
    assert result["report"] == (data if file else "report")
    assert result["output_kind"] == ("file" if file else "message")
    assert result.get("assistant_reply") == ("report" if contents == "file" else None)


@pytest.mark.parametrize("text", ['"a" * 16001', '"a\\x00b"', '"\\ud800"'])
async def test_an_invalid_terminal_message_cannot_hide_behind_a_valid_file(monkeypatch, text):
    from pathlib import Path

    spec = install(monkeypatch, "codex", "completed", peer=PEER.replace('"report"', text))
    spawn = runners.spawn

    async def run(args):
        mount = next(a for a in args if a.startswith("--mount=type=bind,"))
        folder = Path(mount.split("src=", 1)[1].split(",dst=")[0])
        (folder / "result.txt").write_text("行程表", encoding="utf-8")
        return await spawn(args)

    monkeypatch.setattr(runners, "spawn", run)

    async def emit(*args):
        pass

    with pytest.raises(ProtocolError):
        await runners.execute("codex", spec, emit, AgentRequest("job", "sample", "text"))
