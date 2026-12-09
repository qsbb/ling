"""Native call bridge. Drivers supply actual local ASR and output completion callbacks."""

from __future__ import annotations

import asyncio
from contextlib import suppress
from typing import Protocol

import httpx


class OutputDevice(Protocol):
    # Advertise only implemented operations. On cancellation the driver must stop
    # the physical output, including queued buffers, before returning.
    actions: set[str]

    async def speak(self, text: str) -> tuple[int, bool]:
        """Return measured playback milliseconds and whether the device reached the end."""
        ...

    async def gesture(self, action: str) -> bool:
        """Return true only after the driver confirms execution."""
        ...


class NativeCall:
    def __init__(self, http: httpx.AsyncClient, device: OutputDevice):
        self.http = http
        self.device = device
        self.path = ""
        self._key = ""
        self._turn = ""
        self._generation = 0
        self._output: asyncio.Task | None = None
        self._turn_lock = asyncio.Lock()

    async def _post(self, suffix: str, body: dict) -> dict:
        result = await self.http.post(
            self.path + suffix, json=body, headers={"X-Ling-Device-Key": self._key}
        )
        result.raise_for_status()
        return result.json()

    async def connect(self, device_id: str, presence: str, *, microphone_granted: bool):
        """Call after local permission/availability checks; never opens a microphone itself."""
        if self.path:
            raise RuntimeError("close the current device session first")
        result = await self.http.post(
            "/v1/embodiment/sessions",
            json={
                "device_id": device_id,
                "presence": presence,
                "actions": sorted(self.device.actions),
            },
        )
        result.raise_for_status()
        credentials = result.json()
        self.path = "/v1/embodiment/sessions/" + credentials["session_id"]
        self._key = credentials["device_key"]
        if microphone_granted:
            await self._post("/grant", {"microphone": True})

    async def _stop_local(self):
        self._generation += 1
        self._turn = ""
        task, self._output = self._output, None
        if task is not None and not task.done():
            task.cancel()
            with suppress(asyncio.CancelledError):
                await task

    async def begin(self) -> str:
        """New local input interrupts playback *before* waiting for any network call."""
        async with self._turn_lock:
            await self._stop_local()
            result = await self._post("/turns", {})
            self._turn = result["turn_id"]
            return self._turn

    async def interrupt(self):
        async with self._turn_lock:
            old = self._turn
            await self._stop_local()
            if old:
                await self._post(f"/turns/{old}/interrupt", {})

    async def observe(self, tid: str, sequence: int, text: str, *, final: bool) -> dict:
        if not tid or tid != self._turn:
            return {"state": "ignored"}
        generation = self._generation
        url = f"/turns/{tid}"
        choice = await self._post(
            url + "/input", {"sequence": sequence, "text": text, "is_final": final}
        )
        if generation != self._generation or tid != self._turn:
            return {"state": "ignored"}
        if choice.get("state") != "offered" or choice.get("turn_id") != tid:
            return choice
        action = choice.get("action")
        if action not in self.device.actions:
            return {"state": "ignored"}

        async def perform():
            # Recheck where output actually starts, not just when the HTTP response arrived.
            if generation != self._generation or tid != self._turn:
                return {"state": "ignored"}
            if action == "speak":
                played_ms, done = await self.device.speak(choice["text"])
                receipt = {"action": "speak", "played_ms": played_ms, "executed": done}
            else:
                done = await self.device.gesture(action)
                receipt = {"action": "gesture", "intent_id": choice["intent_id"], "executed": done}
            if generation != self._generation or tid != self._turn:
                return {"state": "ignored"}
            return await self._post(url + "/receipt", receipt)

        self._output = asyncio.create_task(perform())
        try:
            return await self._output
        except asyncio.CancelledError:
            if generation == self._generation:
                raise
            return {"state": "interrupted"}

    async def close(self):
        async with self._turn_lock:
            await self._stop_local()
            if self.path:
                try:
                    await self._post("/end", {})
                finally:
                    self._key = self.path = ""
