"""Native CLI protocols. A terminal report is still untrusted input for Ling."""

from __future__ import annotations

import json
import uuid
from collections import deque

from ling.ports.agent import InputGate


class ProtocolError(Exception):
    pass


def require(ok):
    if not ok:
        raise ProtocolError()


def blocks(items):
    return "".join(b["text"] for b in items if b.get("type") == "text")


class Stream:
    def __init__(self, process, emit, release_input: InputGate | None = None) -> None:
        self.release_input = release_input
        self.io = process
        self.emit = emit
        self.sid = ""
        self.turn = ""
        self.index = 0
        self.pending: deque[dict] = deque()
        self.kind = "jsonrpc"
        self.unresolved = False
        self.tokens: int | None = None

    def usage(self, data, *, cumulative=False):
        total = (data or {}).get("totalTokens")
        if type(total) is int and 0 <= total < 2**53:
            self.tokens = total if cumulative else (self.tokens or 0) + total

    async def write(self, payload: bytes, *, assignment: bool):
        # Initial handshakes and shutdown can run without any task material.
        if assignment and self.release_input:
            if not await self.release_input(lambda: self.io.stdin.write(payload)):
                self.io.stdin.close()
                raise ProtocolError()
        else:
            self.io.stdin.write(payload)
        await self.io.stdin.drain()

    async def send(self, obj, *, assignment=False):
        payload = json.dumps(obj, ensure_ascii=False, separators=(",", ":")).encode() + b"\n"
        await self.write(payload, assignment=assignment)

    async def receive(self):
        while True:
            raw = await self.io.stdout.readline()
            require(raw.endswith(b"\n"))
            obj = json.loads(raw)
            require(isinstance(obj, dict))
            if "id" in obj and "method" in obj:
                method = obj["method"]
                if method == "approval/request":
                    reply = {"outcome": "rejected"}
                elif method == "user-question/ask":
                    reply = {"cancelled": True}
                    self.unresolved = True
                elif method in {
                    "item/commandExecution/requestApproval",
                    "item/fileChange/requestApproval",
                }:
                    reply = {"decision": "decline"}
                else:
                    await self.send(
                        {
                            "id": obj["id"],
                            "jsonrpc": "2.0",
                            "error": {"code": -32601, "message": "not authorized"},
                        }
                    )
                    continue
                await self.send({"id": obj["id"], "jsonrpc": "2.0", "result": reply})
                continue
            if obj.get("type") == "extension_ui_request":
                self.unresolved = True
                await self.send(
                    {"id": obj["id"], "type": "extension_ui_response", "cancelled": True}
                )
                continue
            return obj

    async def call(self, method, params=None, *, assignment=False):
        self.index += 1
        key = str(self.index)
        frame = {"id": key, "method": method}
        if self.kind == "pi":
            frame = {"id": key, "type": method, **(params or {})}
        else:
            if self.kind == "dsh":
                frame["jsonrpc"] = "2.0"
            if params is not None:
                frame["params"] = params
        await self.send(frame, assignment=assignment)
        while True:
            obj = await self.receive()
            if obj.get("id") == key:
                if self.kind == "pi":
                    require(
                        obj.get("type") == "response"
                        and obj.get("command") == method
                        and obj.get("success") is True
                    )
                    return obj.get("data") or {}
                require("result" in obj and not obj.get("error"))
                return obj["result"]
            require(len(self.pending) < 8192)
            self.pending.append(obj)

    async def event(self):
        return self.pending.popleft() if self.pending else await self.receive()

    async def stop(self):
        if self.kind == "codex" and self.turn:
            await self.send(
                {
                    "id": "stop",
                    "method": "turn/interrupt",
                    "params": {"threadId": self.sid, "turnId": self.turn},
                }
            )
        elif self.kind == "dsh":
            await self.send({"jsonrpc": "2.0", "id": "stop", "method": "shutdown"})
        elif self.kind == "pi":
            for method in ("clear_queue", "abort"):
                await self.send({"id": method, "type": method})


async def codex(s, spec, prompt):
    hello = await s.call("initialize", {"clientInfo": {"name": "ling", "version": "1"}})
    require(hello.get("userAgent"))
    await s.send({"method": "initialized"})
    if prompt is None:
        return hello["userAgent"].split(" ")[0]
    session = await s.call(
        "thread/start",
        {
            "cwd": "/work",
            "approvalPolicy": "never",
            "sandbox": "workspace-write",
            "model": spec.model,
            "modelProvider": spec.provider,
            "ephemeral": True,
        },
    )
    s.sid = session["thread"]["id"]
    require(
        s.sid
        and session.get("modelProvider") == spec.provider
        and session.get("model") == spec.model
        and session.get("sandbox", {}).get("type") in {"workspaceWrite", "readOnly"}
    )
    result = await s.call(
        "turn/start",
        {"threadId": s.sid, "input": [{"type": "text", "text": prompt, "text_elements": []}]},
        assignment=True,
    )
    s.turn = result["turn"]["id"]
    require(s.turn)
    await s.emit("started", s.sid, s.turn)
    answer = ""
    while True:
        obj = await s.event()
        data = obj.get("params", {})
        if data.get("threadId") != s.sid:
            continue
        if obj.get("method") == "thread/tokenUsage/updated" and data.get("turnId") == s.turn:
            s.usage(data["tokenUsage"]["total"], cumulative=True)
        item = data.get("item", {})
        if (
            obj.get("method") == "item/completed"
            and data.get("turnId") == s.turn
            and item.get("type") == "agentMessage"
        ):
            answer = item["text"]
        if obj.get("method") == "turn/completed" and data["turn"]["id"] == s.turn:
            status = data["turn"]["status"]
            await s.emit(
                "completed"
                if status == "completed"
                else "interrupted"
                if status == "interrupted"
                else "failed",
                s.sid,
                s.turn,
            )
            require(status == "completed" and not data["turn"].get("error"))
            return answer


async def dsh(s, spec, prompt):
    info = await s.call(
        "initialize",
        {
            "cwd": "/work",
            "provider": spec.provider,
            "model": spec.model,
            "approvalRequests": True,
            "capabilities": {"userQuestions": True},
        },
    )
    require(info["serverInfo"]["name"] == "deepseek-harness-sdk-runtime")
    if prompt is None:
        await s.call("shutdown")
        return info["serverInfo"]["version"]
    s.sid = "session-" + str(uuid.uuid4())
    out = await s.call(
        "session/prompt",
        {"sessionId": s.sid, "contentBlocks": [{"type": "text", "text": prompt}]},
        assignment=True,
    )
    s.turn = out["messageId"]
    require(s.turn)
    await s.emit("queued", s.sid, s.turn)
    await s.call("session/wait", {"sessionId": s.sid})
    seen = False
    terminal = None
    answer = ""
    seq = -1
    for obj in s.pending:
        p = obj.get("params", {})
        if obj.get("method") == "subagent.started":
            raise ProtocolError()
        if obj.get("method") != "session.event" or p.get("sessionId") != s.sid:
            continue
        event = p["event"]
        kind, data = event["type"], event["data"]
        if kind == "agent/inbox/spliced" and data["inserted"]:
            # Consuming an item emits another splice with an empty insertion.
            # A different nonempty input cannot belong to this single-use session.
            require(not seen and [m.get("id") for m in data["inserted"]] == [s.turn])
            seen = True
        if not seen:
            continue
        if "seq" in event:
            require(event["seq"] > seq)
            seq = event["seq"]
        if kind == "turn/start":
            answer = ""
            terminal = None
        elif kind == "assistant/message":
            source = data["message"].get("source", {})
            require(source.get("provider") == spec.provider and source.get("model") == spec.model)
            s.usage(data.get("usage"))
            answer = blocks(data["message"]["content"])
        elif kind == "turn/end":
            terminal = data["reason"]["kind"]
    require(seen and terminal == "completed" and not s.unresolved)
    await s.call("shutdown")
    await s.emit("completed", s.sid, s.turn)
    return answer


async def headless(s, spec, prompt):
    require(prompt is not None)
    await s.write(prompt.encode(), assignment=True)
    s.io.stdin.close()
    while True:
        obj = await s.event()
        if obj["type"] == "session":
            require(not s.sid)
            s.sid = obj["sessionId"]
            await s.emit("started", s.sid, "")
        elif obj["type"] == "error":
            raise ProtocolError()
        elif obj["type"] == "final":
            require(s.sid and obj["sessionId"] == s.sid and obj["reason"]["kind"] == "completed")
            require(await s.io.wait() == 0)
            await s.emit("completed", s.sid, "")
            return obj["text"]


async def pi(s, spec, prompt):
    state = await s.call("get_state")
    s.sid = state["sessionId"]
    require(s.sid and not state.get("isStreaming") and not state.get("pendingMessageCount"))
    if prompt is None:
        return "rpc/get_state"
    selected = state.get("model") or {}
    require(selected.get("provider") == spec.provider and selected.get("id") == spec.model)
    out = await s.call("prompt", {"message": prompt}, assignment=True)
    status = out["disposition"]
    require(status in {"started", "queued"})
    await s.emit(status, s.sid, "")
    started = status == "started"
    last = None
    while True:
        event = await s.event()
        if event["type"] == "agent_start":
            started = True
            last = None
        if event["type"] == "message_end" and event["message"].get("role") == "assistant":
            last = event["message"]
            s.usage(last.get("usage"))
        if event["type"] == "agent_settled":
            require(
                started
                and event.get("aborted") is False
                and last
                and last.get("model") == spec.model
                and last.get("provider") == spec.provider
                and not last.get("errorMessage")
                and last.get("stopReason") == "stop"
                and not s.unresolved
            )
            final = await s.call("get_state")
            require(
                final["sessionId"] == s.sid
                and not final.get("isStreaming")
                and not final.get("pendingMessageCount")
            )
            await s.emit("settled", s.sid, "")
            return blocks(last["content"])


ADAPTERS = {"codex": codex, "dsh": dsh, "pi": pi, "headless": headless}
