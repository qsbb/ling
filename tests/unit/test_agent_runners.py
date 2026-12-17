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
    print("fixture/1")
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


def install(monkeypatch, kind, mode):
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
            [sys.executable, "-I", "-c", PEER, kind, "version" if "--version" in args else mode]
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
