"""Private memory changes over extended time, using a fictional Web subject."""

from __future__ import annotations

import json
import os
from pathlib import Path

import httpx
import pytest

from tests.simulation.long_life import JOB, NEW, OLD, PERSONAS, PET, replay

pytestmark = pytest.mark.w0_web


def _save(report):
    directory = os.environ.get("LING_SIM_REPORT_DIR")
    if directory:
        root = Path(directory)
        root.mkdir(parents=True, exist_ok=True)
        name = f"{report['days']}-{report['persona']}-{report['mode']}.json"
        with (root / name).open("x", encoding="utf-8") as output:
            print(json.dumps(report, indent=2, ensure_ascii=False), file=output)


@pytest.mark.parametrize("persona", PERSONAS)
async def test_long_life(logged_in, monkeypatch, persona):
    days = int(os.environ.get("LING_SIM_DAYS", "30"))
    report = await replay(logged_in, monkeypatch, persona=persona, days=days)
    assert sum(report["nights"].values()) == days
    assert report["reminder_day"] == days // 2 + 1
    assert report["actions"] == (
        ["act", "save_work", "finish"] if persona == "writer" else ["act", "stop"]
    )
    _save(report)


async def _ask(messages, *, transport=None):
    """Forward selected calls from the fictional test fixture. No headers or raw responses in reports."""
    url, model, key = (
        os.environ[name] for name in ("LING_QA_CHAT_URL", "LING_QA_MODEL", "LING_QA_API_KEY")
    )
    payload = {
        "model": model,
        "messages": [{"role": m.role, "content": m.content} for m in messages],
        "max_tokens": 6144,
        "stream": False,
    }
    async with httpx.AsyncClient(transport=transport, timeout=60, trust_env=False) as client:
        response = await client.post(url, headers={"Authorization": f"Bearer {key}"}, json=payload)
    if response.status_code != 200:
        raise RuntimeError(f"simulation HTTP {response.status_code}")
    data = response.json()
    choice = data["choices"][0]
    content = choice["message"].get("content")
    if choice["finish_reason"] != "stop" or not content or not content.strip():
        raise RuntimeError("incomplete simulation response")
    if key in content or key in data["model"]:
        raise RuntimeError("unsafe simulation response")
    return data["model"], content


@pytest.mark.skipif(os.environ.get("LING_RUN_REAL_REUNION") != "1", reason="live dialogue opt-in")
@pytest.mark.parametrize("persona", PERSONAS)
async def test_real_reunion(logged_in, monkeypatch, persona):
    days = int(os.environ.get("LING_SIM_DAYS", "30"))
    report = await replay(
        logged_in,
        monkeypatch,
        persona=persona,
        days=days,
        live=_ask,
        live_solitude=os.environ.get("LING_SIM_LIVE_SOLITUDE") == "1",
    )
    _save(report)
    print(json.dumps(report, ensure_ascii=False))


@pytest.mark.parametrize("choice", ["act", "rest", "body", "dialogue-only"])
async def test_reunion_wire(logged_in, monkeypatch, choice):
    """Check the live branch including what actually reaches and returns from Web, offline."""
    monkeypatch.setenv("LING_QA_CHAT_URL", "https://example.invalid/chat/completions")
    monkeypatch.setenv("LING_QA_MODEL", "fictional")
    monkeypatch.setenv("LING_QA_API_KEY", "fixture-header-only")
    sent = []

    def receive(request):
        body = json.loads(request.content)
        sent.append(body["messages"])
        assert request.headers["Authorization"] == "Bearer fixture-header-only"
        assert "fixture-header-only" not in request.content.decode()
        assert body["model"] == "fictional"
        last = body["messages"][-1]["content"]
        if JOB in last:
            content = f"好久不见！是{NEW}吧？"
        else:
            scene = json.loads(last)
            if "刚开始的时段" in scene:
                content = {
                    "rest": '{"action":"rest"}',
                    "body": '{"action":"body","kind":"rest","movement":"闭目养神","minutes":10}',
                    "act": '{"action":"act","goal":"写段随笔"}',
                }[choice]
            elif "尝试的动作" in scene:
                content = '{"subject":"self","recipient":"self","outcome":"done"}'
            elif scene["上一步真实结果"]:
                assert "风中散落的叶子" in last
                content = '{"action":"finish"}'
            else:
                content = '{"action":"save_work","format":"md","text":"风中散落的叶子"}'
        return httpx.Response(
            200,
            json={
                "model": "reunion-fixture",
                "choices": [{"finish_reason": "stop", "message": {"content": content}}],
            },
        )

    async def mock(messages):
        return await _ask(messages, transport=httpx.MockTransport(receive))

    report = await replay(
        logged_in,
        monkeypatch,
        persona="writer",
        days=30,
        live=mock,
        live_solitude=choice != "dialogue-only",
    )
    if choice == "dialogue-only":
        assert len(sent) == 1 and not report["life_calls"]
    elif choice == "body":
        assert len(sent) == 3 and report["body"] == [{"kind": "rest", "outcome": "done"}]
    elif choice == "rest":
        assert len(sent) == 2 and report["activity"] is None and not report["works"]
        assert report["schedule"] == {"choice": "rest", "outcome": "skipped"}
    else:
        assert len(sent) == 4 and report["activity"] == "completed"
        assert report["works"] == ["风中散落的叶子"]
    messages = sent[-1]
    assert [m["role"] for m in messages if m["role"] != "system"] == ["user"]
    assert JOB in messages[-1]["content"]
    system = "\n".join(m["content"] for m in messages if m["role"] == "system")
    assert NEW in system and OLD not in system and PET not in system
    assert report["model"] == "reunion-fixture"
    assert report["reply_facts"] == [NEW]
