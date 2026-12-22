"""Exercise the shipped API and local driver's physical-output boundary without hardware."""

import asyncio
from dataclasses import replace

from connectors.sdk.embodiment import NativeCall
from sqlalchemy import select

from ling.api.routes import embodiment
from ling.domains.activity.service import ActivityService
from ling.domains.persona.profile import PersonaProfile, ProfileEntry
from ling.domains.persona.service import PersonaService, empty_persona_view
from ling.infra.db import session_scope
from ling.infra.models import Operation, utcnow
from ling.kernel import independent_activity


async def test_native_rounds_are_local_interruptible_and_receipted(logged_in, monkeypatch):
    transcript_seen, physical = [], []
    slow_started, slow_return = asyncio.Event(), asyncio.Event()
    playing, never_end = asyncio.Event(), asyncio.Event()

    original = embodiment._decision

    async def decide(settings, model, prompt, data, *, profile, speech_endpoint, **kwargs):
        assert profile == "dialogue.fast"
        assert speech_endpoint == "realtime:embodiment"
        return await original(settings, model, prompt, data, profile=profile, speech_endpoint=speech_endpoint, **kwargs)

    async def persona(self, snapshot):
        return replace(empty_persona_view(), profile=PersonaProfile(entries=(
            ProfileEntry(id="a", text="分享山路见闻", purposes=("dialogue",)),
            ProfileEntry(id="b", text="非公开便签", audience="private"),
            ProfileEntry(id="c", text="日程专用", purposes=("agenda",)),
            ProfileEntry(id="d", text="仅限写作时参考", kind="example"),
        )))

    async def request(router, cfg, *, observation, **kwargs):
        data = observation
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

    async def focus(visibility, fact):
        async with session_scope() as db:
            svc = ActivityService(db, actor_id=logged_in.settings.actor_id)
            view = await svc.propose(
                kind="livestream", origin="tool_receipt", visibility=visibility
            )
            await svc.transition(view.activity_id, "running")
            await svc.observe(
                view.activity_id,
                receipt_ref=view.activity_id,
                at=utcnow(),
                foreground=True,
                focus=fact,
            )

    await focus("public", "公开场次观察哨兵")
    monkeypatch.setattr(embodiment, "_decision", decide)
    monkeypatch.setattr(PersonaService, "get_or_none", persona)
    monkeypatch.setattr(independent_activity, "request_behavior", request)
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
    assert "分享山路见闻" in str(transcript_seen[0])
    assert "仅限写作时参考" not in str(transcript_seen[0])
    assert "日程专用" not in str(transcript_seen[0]) and "非公开便签" not in str(transcript_seen[0])
    assert transcript_seen[0]["当前可公开的活动"]["焦点"] == "公开场次观察哨兵"
    await focus("actor_private", "不可进入当前设备输入的其他私事")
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
    assert transcript_seen[-1]["当前可公开的活动"] is None
    assert "不可进入当前设备输入的其他私事" not in str(transcript_seen)
    assert physical == ["start:barge", "stopped:barge", "start:new", "done:nod"]
    await call.close()
    async with session_scope() as db:
        rows = (
            await db.scalars(select(Operation).where(Operation.kind.like("embodiment.%")))
        ).all()
        assert {r.kind for r in rows} == {"embodiment.speak", "embodiment.gesture"}
        assert len(rows) == 2
        assert all(r.state == "succeeded" and r.subject_id == logged_in.subject_id for r in rows)
        assert all("text" not in r.payload and "transcript" not in r.payload for r in rows)
