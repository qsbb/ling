"""Standalone Ling v1 client. No imports from Ling or the rest of connectors."""

from __future__ import annotations

import asyncio
import contextlib
import json
import secrets
from pathlib import Path

import httpx
from websockets.asyncio.client import connect
from websockets.exceptions import ConnectionClosed


class Client:
    """Handlers receive (invoke_frame, progress) and return a result or evidence dict."""

    def __init__(self, device, resource, token="", journal=None):
        self.device, self.resource, self.token = device, resource, token
        self.handlers: dict = {}
        self.revision = secrets.token_hex(8)
        self.journal = Path(journal) if journal else None
        self.records: dict = {}
        if self.journal and self.journal.exists():
            self.records = json.loads(self.journal.read_text(encoding="utf8"))
        self.jobs: dict = {}
        self.inbox: asyncio.Queue = asyncio.Queue()
        self.ready = asyncio.Event()
        self.link = None
        self.lease = ""
        self.dirty = asyncio.Event()

    def register(self, capability, handler=None):
        self.handlers[capability["id"]] = (capability, handler)
        self.changed()

    def remove(self, name):
        del self.handlers[name]
        self.changed()

    def changed(self):
        self.revision = secrets.token_hex(8)
        self.dirty.set()

    def hello(self):
        return dict(type="hello", version="1", device=self.device)

    def catalog(self, frame):
        self.dirty.clear()
        return dict(
            type="catalog.result",
            resource=self.resource,
            revision=self.revision,
            capabilities=[c for c, _ in self.handlers.values()],
            request_id=frame["request_id"],
        )

    def headers(self):
        return {"Authorization": "Bearer " + self.token} if self.token else {}

    async def event(self, capability, text=None, event_id=None, *, turn_id=None):
        if not self.link or not self.ready.is_set():
            raise RuntimeError("device offline")
        frame = dict(
            type="interrupt" if text is None else "input.final",
            capability=capability,
            event_id=event_id or secrets.token_hex(12),
        )
        if text is not None:
            frame["text"] = text
        if turn_id and text is None:
            frame["turn_id"] = turn_id
        await self.link(frame)
        return frame["event_id"]

    async def audio(self, base_url, endpoint, frame):
        """Use an operator-configured Ling origin only. No link secret in the URL."""
        oid = frame["audio_ref"]
        if (
            not self.lease
            or oid != frame["operation_id"]
            or not oid.startswith("uc_")
            or not oid[3:].isalnum()
        ):
            raise ValueError("invalid audio reference")
        async with httpx.AsyncClient(trust_env=False, timeout=6) as client:
            response = await client.get(
                f"{base_url.rstrip('/')}/v1/universal/{endpoint}/audio/{oid}",
                headers={**self.headers(), "X-Ling-Link": self.lease},
            )
            response.raise_for_status()
            return response.headers["content-type"], response.content

    def save(self, frame):
        self.records[frame["operation_id"]] = frame
        if self.journal:
            tmp = self.journal.with_suffix(".tmp")
            tmp.write_text(json.dumps(self.records), encoding="utf8")
            tmp.replace(self.journal)
        return frame

    async def respond(self, frame, emit=None):
        kind = frame["type"]
        if kind == "hello":
            return self.hello()
        if kind == "catalog.list":
            return self.catalog(frame)
        oid = frame["operation_id"]
        base = dict(type="receipt", operation_id=oid, generation=frame["generation"])
        previous = self.records.get(oid)
        if kind == "status":
            old = frame["original_generation"]
            if (
                previous
                and previous["generation"] == old
                and previous["state"] not in ("accepted", "started")
            ):
                return {**previous, **base, "original_generation": old}
            return dict(
                **base,
                state="unknown",
                sequence=(previous or {}).get("sequence", 0) + 1,
                original_generation=old,
            )
        if kind == "cancel":
            if oid in self.jobs:
                self.jobs[oid].cancel()
                return None
            return previous or dict(**base, state="unknown", sequence=1)
        if kind != "invoke":
            raise ValueError("unexpected frame")
        if previous:
            return previous
        spec, handler = self.handlers.get(frame["capability"], ({}, None))
        schema = spec.get("intentSchema" if frame["mode"] == "intent" else "inputSchema")
        if (
            not handler
            or frame["resource"] != self.resource
            or frame["revision"] != self.revision
            or frame["mode"] not in spec.get("modes", ["exact"])
            or frame["remaining_ms"] <= 0
        ):
            return self.save(dict(**base, state="rejected", sequence=1))
        from jsonschema import Draft202012Validator

        if schema is None and spec["kind"] in ("speech", "message", "display"):
            schema = {
                "properties": {"text": {"type": "string", "minLength": 1, "maxLength": 8000}},
                "required": ["text"],
            }
        if not Draft202012Validator(
            {**(schema or {}), "type": "object", "additionalProperties": False}
        ).is_valid(frame["args"]):
            return self.save(dict(**base, state="rejected", sequence=1))
        self.save(dict(**base, state="accepted", sequence=1))
        seq = 1

        async def progress(state="started", **evidence):
            nonlocal seq
            seq += 1
            update = self.save(dict(**base, sequence=seq, state=state, evidence=evidence))
            if emit:
                await emit(update)

        self.jobs[oid] = asyncio.current_task()
        try:
            async with asyncio.timeout(frame["remaining_ms"] / 1000):
                data = await handler(frame, progress)
            key = "result" if spec["kind"] == "tool" else "evidence"
            final = dict(**base, sequence=seq + 1, state="completed", **{key: data or {}})
        except asyncio.CancelledError:
            final = dict(**base, sequence=seq + 1, state="cancelled")
        except Exception:
            final = dict(**base, sequence=seq + 1, state="unknown")
        finally:
            self.jobs.pop(oid, None)
        return self.save(final)

    async def _run(self, receive, send):
        tasks = set()

        async def answer(frame):
            reply = await self.respond(frame, send)
            if reply:
                await send(reply)

        async def notify():
            while True:
                await self.dirty.wait()
                self.dirty.clear()
                await send({"type": "catalog.changed"})

        self.link = send
        watch = asyncio.create_task(notify())
        try:
            while True:
                frame = await receive()
                kind = frame["type"]
                if kind == "catalog.list":
                    await send(self.catalog(frame))
                elif kind == "catalog.accepted":
                    self.ready.set()
                elif kind in ("invoke", "status", "cancel"):
                    task = asyncio.create_task(answer(frame))
                    tasks.add(task)
                    task.add_done_callback(tasks.discard)
                elif kind != "idle":
                    await self.inbox.put(frame)
        finally:
            self.ready.clear()
            self.link = None
            watch.cancel()
            await asyncio.gather(watch, *tasks, return_exceptions=True)

    async def websocket(self, ws):
        async def send(frame):
            await ws.send(json.dumps(frame, ensure_ascii=False))

        async def receive():
            return json.loads(await ws.recv())

        await send(self.hello())
        welcome = await receive()
        self.lease = welcome["lease"]
        self.dirty.clear()
        await self._run(receive, send)

    async def reverse(self, url):
        async with connect(url, additional_headers=self.headers(), proxy=None) as ws:
            await self.websocket(ws)

    async def poll(self, url):
        queue: asyncio.Queue = asyncio.Queue()
        async with httpx.AsyncClient(headers=self.headers(), trust_env=False, timeout=60) as http:

            async def post(frame):
                r = await http.post(url, json=frame)
                r.raise_for_status()
                return r.json()

            self.lease = (await post(self.hello()))["lease"]
            http.headers["X-Ling-Link"] = self.lease

            async def send(frame):
                await queue.put(await post(frame))

            async def receive():
                try:
                    return await asyncio.wait_for(queue.get(), 0.15)
                except TimeoutError:
                    return await post({"type": "claim"})

            self.dirty.clear()
            await self._run(receive, send)

    def authorized(self, headers):
        return not self.token or secrets.compare_digest(
            headers.get("authorization", ""), "Bearer " + self.token
        )

    async def serve_ws(self, host, port):
        from websockets.asyncio.server import serve

        async def handler(ws):
            if not self.authorized(ws.request.headers) or self.link:
                return await ws.close(1008)
            with contextlib.suppress(OSError, ConnectionClosed):
                await self.websocket(ws)

        return await serve(handler, host, port)

    async def http(self, scope, receive, send):
        """ASGI callback. Run with lifespan off in a single worker."""
        headers = {k.decode().lower(): v.decode("latin1") for k, v in scope["headers"]}
        status, reply = 403, {}
        if scope["method"] == "POST" and self.authorized(headers):
            raw = bytearray()
            while True:
                msg = await receive()
                if msg["type"] == "http.disconnect":
                    return
                raw.extend(msg["body"])
                if len(raw) > 262144:
                    return await _response(send, 413, {})
                if not msg.get("more_body"):
                    break
            self.lease = headers.get("x-ling-link", "")
            reply = await self.respond(json.loads(raw))
            status = 200
        await _response(send, status, reply)


async def _response(send, status, data):
    await send(
        {
            "type": "http.response.start",
            "status": status,
            "headers": [(b"content-type", b"application/json")],
        }
    )
    await send({"type": "http.response.body", "body": json.dumps(data).encode()})
