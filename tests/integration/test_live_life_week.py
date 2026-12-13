"""Separate, explicit opt-in for a paid, accelerated week. This never sends to QQ."""

from __future__ import annotations

import json
import os
from pathlib import Path

import httpx
import pytest

from tests.simulation.week import replay

pytestmark = pytest.mark.w0_web


@pytest.mark.parametrize("separate", [False, True], ids=["follow", "separate"])
async def test_replay_actual_boundaries_and_workshop(logged_in, monkeypatch, separate):
    """A deterministic HTTP fixture proves the runner can observe a real work receipt."""
    trace = {"days": [], "requests": []}

    choices = {"memory.extract": "remember"}
    if separate:
        choices.update({"life.plan": "calendar", "life.action": "workshop"})

    def respond(request):
        body = json.loads(request.content)
        user = body["messages"][-1]["content"]
        action = None
        if trace["stage"] == "plan":
            date = trace["date"]
            text = json.dumps({"segments": [
                {"kind": "work", "title": "短篇", "flexibility": "flexible", "place_id": None,
                 "start_at": date + "T13:00:00+08:00", "end_at": date + "T15:00:00+08:00"},
            ]})
        elif trace["stage"] == "motive":
            text = '{"action":"act","goal":"试写一个段落"}'
        elif trace["stage"] == "step":
            if json.loads(user)["上一步真实结果"] is None:
                assert "activity_save_work" in [tool["function"]["name"] for tool in body["tools"]]
                action = {"name": "activity_save_work", "arguments": json.dumps(
                    {"format": "md", "text": "风把一张票吹进了旧站台。"}
                )}
                text = ""
            else:
                assert "风把一张票" in user
                text = '{"action":"finish"}'
        elif trace["stage"] == "reflection":
            text = "[]"
        else:
            text = "我在听。"
        delta = ({"tool_calls": [{"index": 0, "type": "function", "id": "save1",
                                 "function": action}]} if action else {"content": text})
        data = {"model": body["model"], "choices": [
            {"delta": delta, "finish_reason": "tool_calls" if action else "stop"}
        ]}
        return httpx.Response(200, text=f"data: {json.dumps(data)}\n\ndata: [DONE]\n\n",
                              headers={"Content-Type": "text/event-stream"})

    await replay(logged_in, monkeypatch, trace, base="https://model.example.test/v1",
                 key="fixture", model="fixture", days=1, transport=httpx.MockTransport(respond),
                 overrides=choices)
    day = trace["days"][0]
    assert day["source"] == "model" and day["offers"] == 1
    assert day["progress"][0]["state"] == "completed"
    assert "逐字读回" in day["progress"][0]["evidence"]
    assert trace["works"][0]["text"] == "风把一张票吹进了旧站台。"
    stages = [req["stage"] for req in trace["requests"]]
    assert stages.count("plan") == stages.count("motive") == 1
    first, second = [i for i, stage in enumerate(stages) if stage == "step"]
    assert first < stages.index("chat") < second
    assert stages.count("chat") == 1 and day["chat"]["initial_decision"] == "pending"
    assert "reflection" in stages
    assert day["chat"]["reply"] == "我在听。"
    expected = {
        "plan": "calendar" if separate else "remember",
        "motive": "workshop" if separate else "fixture",
        "step": "workshop" if separate else "fixture",
        "chat": "fixture",
        "reflection": "remember",
    }
    assert all(r["model"] == expected[r["stage"]] for r in trace["requests"])
    usage = (await logged_in.client.get("/v1/settings/usage")).json()
    by_profile = {entry["profile"]: entry for entry in usage["profile_usage"]}
    assert {p: row["calls"] for p, row in by_profile.items()} == {
        "life.plan": 1, "life.action": 3, "dialogue.fast": 1,
        "memory.extract": stages.count("reflection"),
    }
    assert all(row["tokens"] > 0 and row["estimated"] for row in by_profile.values())
    assert sum(row["tokens"] for row in by_profile.values()) == usage["usage"]["week"]["used_tokens"]


@pytest.mark.skipif(os.getenv("LING_RUN_REAL_WEEK") != "1", reason="requires explicit live week opt-in")
async def test_live_life_week(logged_in, monkeypatch):
    """Use only an explicitly supplied compatible endpoint, model, credential and new report path."""
    base = os.environ["LING_REAL_PROVIDER_BASE_URL"].rstrip("/")
    model = os.environ["LING_REAL_PROVIDER_MODEL"]
    key = os.environ["LING_WEEK_KEY"]
    report = Path(os.environ["LING_WEEK_TRACE"])
    assert key and model and base.startswith(("http://", "https://"))
    trace = {"days": [], "requests": []}
    with report.open("x", encoding="utf-8") as stream:
        try:
            await replay(logged_in, monkeypatch, trace, base=base, key=key, model=model)
        finally:
            stream.write(json.dumps(trace, ensure_ascii=False, indent=2).replace(key, "[redacted]"))
    assert len(trace["days"]) == 7
    assert any(day["source"] == "model" for day in trace["days"])
    assert any(day.get("chat", {}).get("reply") for day in trace["days"])
    assert all(r.get("http") == 200 and r.get("finish") for r in trace["requests"])
    assert {r["stage"] for r in trace["requests"]} >= {"plan", "motive", "chat", "reflection", "group"}
