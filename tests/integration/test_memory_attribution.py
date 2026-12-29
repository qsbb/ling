from unittest.mock import AsyncMock

import pytest
from sqlalchemy import select

from ling.contracts.v1 import Origin, Visibility
from ling.domains.memory.service import MemoryHit, MemoryService, RecallResult
from ling.infra.db import session_scope
from ling.infra.models import (
    ActorEvent,
    MemoryRow,
)
from ling.kernel.context import ContextCompiler
from ling.kernel.living_hooks import MENTION_POLICIES_FILENAME, read_mention_policies
from ling.models.fake import FakeProvider
from ling.ports.model import ModelChunk
from tests.integration.test_awareness_isolation import _set_mode, _window
from tests.integration.test_independent_activity import _base
from tests.integration.test_independent_onebot import _completed_prompt, _consent, _qq
from tests.integration.test_private_continuity import ROUTES, _preview
from tests.integration.test_w0_web import _new_session, _send


@pytest.mark.parametrize(
    "mode,text,line,expected",
    [
        ("per_window", "我住在杭州。", "这个人住在 杭州", False),
        ("continuous", "我住在杭州。", "这个人住在 杭州", True),
        ("continuous", "他说，我住在火星。", "这个人住在 火星", False),
        ("continuous", "我住在火星这句话是假的。", "这个人住在 火星", False),
        ("continuous", "有人说“我住在火星”。", "这个人住在 火星", False),
        ("continuous", "我住在火星吗？", "这个人住在 火星", False),
        ("continuous", "如果我住在火星，能看见地球吗？", "这个人住在 火星", False),
        ("continuous", "我住在火星吧。", "这个人住在 火星", False),
        ("continuous", "我喜欢酒吧。", "这个人喜欢 酒吧", True),
    ],
)
async def test_awareness(logged_in, monkeypatch, mode, text, line, expected):
    env = logged_in
    _, source = await _base(env, monkeypatch)
    await _set_mode(env, mode)
    await _completed_prompt(await _qq(env, 688411, text))
    private = await _window(env, title="新窗口")
    group = await _window(env, visibility="group_scope", title="群")

    async def inspect(wid):
        async with session_scope() as s:
            result = await ContextCompiler(s, data_dir=env.settings.data_dir).compile(
                subject_id=env.subject_id, window_id=wid, user_text="今天怎么样"
            )
            return [m.content for m in result.messages if line in m.content], result.context_sources

    await _consent(env, "memory.cross_device")
    if expected:
        assert not (await inspect(private))[0]
    if mode == "continuous":
        assert (await env.client.put(ROUTES, json=await _preview(env, source, private))).is_success
    visible, refs = await inspect(private)
    assert bool(visible) == expected and not (await inspect(group))[0]
    if expected:
        from ling.kernel.pending_reply import projections_current

        derived = {r for r in refs if r.startswith("awareness:")}
        assert derived
        async with session_scope() as db:
            assert await projections_current(db, sources=derived, window_id=private, subject_id=env.subject_id)
        changed = await _preview(env, source, private)
        assert (await env.client.put(ROUTES, json={**changed, "enabled": False})).is_success
        assert not (await inspect(private))[0]
        async with session_scope() as db:
            assert not await projections_current(db, sources=derived, window_id=private, subject_id=env.subject_id)


@pytest.mark.parametrize(
    "feedback",
    [
        "我记错了车次。",
        "咱们先别提胶片摄影了，聊点别的。",
        "我最近胃不舒服。",
        "咱们先别提航海展了，聊点别的。",
        "今天天气很好。",
    ],
)
async def test_mentions(logged_in, monkeypatch, feedback):
    env = logged_in
    wid = await _new_session(env.client)
    hits = [
        MemoryHit(
            key,
            "assertion",
            text,
            Origin.user_statement,
            Visibility.subject_private,
            0.95,
            [f"message:{key}"],
            1.0,
            None,
        )
        for key, text in (("exhibit", "上周参观了航海展"), ("photo", "最近在练习胶片摄影"))
    ]
    async with session_scope() as db:
        for hit in hits:
            db.add(
                MemoryRow(
                    id=hit.memory_id,
                    subject_id=env.subject_id,
                    kind="assertion",
                    source_window_id=wid,
                    text=hit.text,
                    origin=hit.origin.value,
                    visibility=hit.visibility.value,
                )
            )
    monkeypatch.setattr(
        MemoryService, "recall", AsyncMock(side_effect=lambda **kw: RecallResult(hits[:]))
    )
    outputs = ["你上次去的航海展，最喜欢哪个展品？", "好，慢慢说。", "好啊。"]
    # Keep the real router: only evidence sent to this provider can be credited.
    original = FakeProvider.stream
    requests = []

    async def reply(self, request):
        if not request.profile.startswith("dialogue"):
            async for chunk in original(self, request):
                yield chunk
            return
        requests.append("\n".join(msg.content for msg in request.messages if msg.role == "system"))
        yield ModelChunk(delta=outputs.pop(0))
        yield ModelChunk(done=True, finish_reason="stop")

    monkeypatch.setattr(FakeProvider, "stream", reply)
    trace = []
    for msg in ["周末可以安排些什么？", feedback, "周末可以怎么安排呢？"]:
        events = await _send(env.client, wid, msg)
        assert events[-1][0] == "turn.completed"
        turn = events[-1][1]["turn_id"]
        async with session_scope() as s:
            event = await s.scalar(
                select(ActorEvent).where(
                    ActorEvent.causation_id == turn, ActorEvent.type == "turn.completed"
                )
            )
            trace.append(
                {
                    "reply": events[-1][1]["message"]["text"],
                    "recalled": event.payload.get("recalled_keys", []),
                }
            )
    policy = read_mention_policies(env.settings.data_dir / MENTION_POLICIES_FILENAME).get(
        env.subject_id, {}
    )
    assert all(hit.text in requests[0] for hit in hits)
    assert not outputs and set(trace[0]["recalled"]) == {"exhibit", "photo"}
    assert "photo" not in policy and "photo" in trace[-1]["recalled"]

    if "航海展" in feedback:
        assert policy["exhibit"] == "avoid_unless_asked" and "exhibit" not in trace[-1]["recalled"]
    else:
        assert not policy
