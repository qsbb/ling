"""Exercise the shipped API and local driver's physical-output boundary without hardware."""

import asyncio

from connectors.sdk.embodiment import NativeCall
from sqlalchemy import select

from ling.api.routes import embodiment
from ling.infra.db import session_scope
from ling.infra.models import Operation


async def test_native_rounds_are_local_interruptible_and_receipted(logged_in, monkeypatch):
    transcript_seen, physical = [], []
    slow_started, slow_return = asyncio.Event(), asyncio.Event()
    playing, never_end = asyncio.Event(), asyncio.Event()

    async def decide(settings, model, prompt, data):
        transcript_seen.append(data)
        text = data["本轮最终转写"]
        if text == "old":
            slow_started.set()
            await slow_return.wait()
        return {"action": "nod" if text == "nod" else "speak", "text": text}

    class Device:
        actions = {"speak", "nod"}

        async def speak(self, text):
            physical.append("start:" + text)
            if text == "barge":
                playing.set()
                try:
                    await never_end.wait()
                except asyncio.CancelledError:
                    physical.append("stopped:" + text)
                    raise
            return 280, True

        async def gesture(self, action):
            physical.append("done:" + action)
            return True

    monkeypatch.setattr(embodiment, "_decision", decide)
    client = logged_in.client
    call = NativeCall(client, Device())
    await call.connect("test-device", "phone_call", microphone_granted=True)
    tid = await call.begin()
    assert (await client.post(call.path + "/turns", json={})).status_code == 404
    assert await call.observe(tid, 0, "not final", final=False) == {"state": "partial"}
    assert not transcript_seen
    delayed = asyncio.create_task(call.observe(tid, 1, "old", final=True))
    await asyncio.wait_for(slow_started.wait(), 5)
    current = await call.begin()
    slow_return.set()
    assert await delayed == {"state": "ignored"}
    assert physical == []
    active = asyncio.create_task(call.observe(current, 0, "barge", final=True))
    await asyncio.wait_for(playing.wait(), 5)
    await call.interrupt()
    assert (await active)["state"] == "interrupted"
    fresh = await call.begin()
    result = await call.observe(fresh, 0, "new", final=True)
    assert result["receipt"]["played_ms"] == 280
    assert result["receipt"]["completed"]
    assert (await call.observe(fresh, 1, "duplicate", final=True))["state"] == "ignored"
    gesture = await call.begin()
    result = await call.observe(gesture, 0, "nod", final=True)
    assert result["receipt"]["executed"]
    assert transcript_seen[-1]["上次设备回执"]["turn_id"] == fresh
    assert physical == ["start:barge", "stopped:barge", "start:new", "done:nod"]
    await call.close()
    async with session_scope() as db:
        rows = (await db.scalars(select(Operation).where(Operation.kind.like("embodiment.%")))).all()
        assert {r.kind for r in rows} == {"embodiment.speak", "embodiment.gesture"}
        assert len(rows) == 2
        assert all(r.state == "succeeded" and r.subject_id == logged_in.subject_id for r in rows)
        assert all("text" not in r.payload and "transcript" not in r.payload for r in rows)
