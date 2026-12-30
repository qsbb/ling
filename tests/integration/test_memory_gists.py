"""Private memory consolidation through the actual turn, worker and read boundaries."""

from __future__ import annotations

import json
import uuid

import pytest
from sqlalchemy import select

from ling import worker
from ling.domains.memory.gist_proposal import validate_proposal
from ling.domains.memory.gist_store import TOPIC
from ling.infra.db import session_scope
from ling.infra.models import MemoryGist, MemoryGistBatch, OutboxEvent
from ling.models.router import StreamOutcome
from ling.ports.model import ModelChunk
from tests.integration.conftest import TestEnv, read_sse
from tests.integration.test_memory_policy import _new_session, _publish

pytestmark = pytest.mark.w0_web
RAW = "昨晚十点四十七才下班，特地绕了二十分钟去旧书店那边看雨后路灯的倒影。"
TITLE = "旧书店外的那条街"
GIST = "下班绕路去看雨后街上的路灯倒影。"


def proposal(text: str = GIST) -> dict:
    return {"recent": None, "events": [{
        "previous": None, "title": {"text": TITLE, "refs": ["a"]},
        "gist": [{"text": text, "refs": ["a"]}], "detail": None,
    }]}


class Router:
    def __init__(self) -> None:
        self.calls: list[dict] = []
        self.result = proposal()

    async def stream(self, config, *, profile, messages, **kw):
        assert profile == "memory.extract" and not kw["allow_fallback"]
        self.calls.append(json.loads(messages[1].content))
        yield ModelChunk(delta=json.dumps(self.result, ensure_ascii=False)), StreamOutcome()
        yield ModelChunk(done=True, finish_reason="stop"), StreamOutcome()


async def submit(env: TestEnv, window: str, text: str = RAW) -> None:
    response = await env.client.post(f"/v1/sessions/{window}/turns", json={
        "client_turn_id": uuid.uuid4().hex, "text": text,
    })
    assert response.status_code == 200
    assert any(name == "turn.completed" for name, _ in await read_sse(response))
    async with session_scope() as db:
        payload = await db.scalar(select(OutboxEvent.payload).where(
            OutboxEvent.topic == "memory.extract",
        ).order_by(OutboxEvent.created_at.desc()).limit(1))
        assert payload and payload["window_id"] == window
    await worker.handle_memory_extract(payload)


async def latest() -> dict:
    async with session_scope() as db:
        payload = await db.scalar(select(OutboxEvent.payload).where(
            OutboxEvent.topic == TOPIC,
        ).order_by(OutboxEvent.created_at.desc()).limit(1))
        assert payload and set(payload) == {"batch_id", "version"}
        return payload


async def start(env: TestEnv, mode: str = "active") -> str:
    await _publish(env, {"memory": {"gist_mode": mode}})
    window = await _new_session(env)
    await submit(env, window)
    return window


async def test_long_source_reaches_refresh_with_its_correction(logged_in: TestEnv, monkeypatch: pytest.MonkeyPatch):
    await _publish(logged_in, {"memory": {"gist_mode": "active"}})
    window = await _new_session(logged_in)
    original = "甲" * 2000 + "更正一下，" + RAW
    await submit(logged_in, window, original)
    router = Router()
    monkeypatch.setattr(worker, "_MEMORY_ROUTER", router)
    await worker.handle_memory_gist(await latest())
    assert router.calls[0]["messages"][0]["text"] == original


async def test_refresh_idempotence(logged_in: TestEnv, monkeypatch: pytest.MonkeyPatch) -> None:
    await start(logged_in)
    payload = await latest()
    router = Router()
    monkeypatch.setattr(worker, "_MEMORY_ROUTER", router)
    await worker.handle_memory_gist(payload)
    await worker.handle_memory_gist(payload)
    assert len(router.calls) == 1
    material = router.calls[0]["messages"]
    assert material[0] == {"id": "a", "role": "user", "text": RAW, "speaker": "对方"}
    assert all(m["speaker"] == {"user": "对方", "actor": "角色本人"}[m["role"]] for m in material)
    async with session_scope() as db:
        assert (await db.scalars(select(MemoryGist.gist))).all() == [GIST]
        batch = await db.get_one(MemoryGistBatch, payload["batch_id"])
        assert batch.version == batch.processed == 1


def test_proposal_checks() -> None:
    assert validate_proposal(proposal(), {"a": RAW}, set()).events
    assert not validate_proposal({"events": [], "recent": None}, {}, set()).events
    for item in ({}, proposal(RAW), proposal("用户：" + RAW), proposal("绕路了58分钟。")):
        with pytest.raises(ValueError):
            validate_proposal(item, {"a": RAW}, set())
    with pytest.raises(ValueError):
        validate_proposal(proposal(), {"b": RAW}, set())


async def test_failure_empty_and_revision(logged_in: TestEnv, monkeypatch: pytest.MonkeyPatch) -> None:
    window = await start(logged_in, "shadow")
    first = await latest()
    router = Router()
    with monkeypatch.context() as patch:
        patch.setattr(worker, "_MEMORY_ROUTER", router)
        router.result = proposal()
        router.result["events"][0]["title"]["refs"] = ["absent"]
        with pytest.raises(RuntimeError, match="校验"):
            await worker.handle_memory_gist(first)
        async with session_scope() as db:
            assert (await db.get_one(MemoryGistBatch, first["batch_id"])).processed == 0
        router.result = {"recent": None, "events": []}
        await worker.handle_memory_gist(first)
        await worker.handle_memory_gist(first)
        assert len(router.calls) == 2
    async with session_scope() as db:
        assert (await db.get_one(MemoryGistBatch, first["batch_id"])).processed == 1
        assert not await db.scalar(select(MemoryGist.id))
    await submit(logged_in, window, "那条小街我画下来了，下次有机会给你看看。")
    second = await latest()
    assert second["batch_id"] == first["batch_id"] and second["version"] == 2
    monkeypatch.setattr(worker, "_MEMORY_ROUTER", router)
    router.result = proposal()
    await worker.handle_memory_gist(first)
    await worker.handle_memory_gist(second)
    assert len(router.calls) == 3
    async with session_scope() as db:
        assert (await db.scalars(select(MemoryGist.title))).all() == [TITLE]


async def test_retraction_during_generation(logged_in: TestEnv, monkeypatch: pytest.MonkeyPatch) -> None:
    from ling.infra.models import Message, utcnow

    window = await start(logged_in)
    await submit(logged_in, window, "今天去看猫了。")
    payload = await latest()

    class Changed(Router):
        async def stream(self, *args, **kwargs):
            async for chunk in super().stream(*args, **kwargs):
                yield chunk
            async with session_scope() as db:
                other = (await db.scalars(select(Message).where(Message.text == "今天去看猫了。"))).one()
                other.retracted_at = utcnow()

    router = Changed()
    monkeypatch.setattr(worker, "_MEMORY_ROUTER", router)
    await worker.handle_memory_gist(payload)
    assert len(router.calls) == 1 and len(router.calls[0]["messages"]) >= 2
    async with session_scope() as db:
        assert not await db.scalar(select(MemoryGist.id))
        assert (await db.get_one(MemoryGistBatch, payload["batch_id"])).processed == 0


async def consolidate(env: TestEnv, monkeypatch: pytest.MonkeyPatch) -> str:
    window = await start(env)
    with monkeypatch.context() as patch:
        patch.setattr(worker, "_MEMORY_ROUTER", Router())
        await worker.handle_memory_gist(await latest())
    return window


async def test_context_and_scope(logged_in: TestEnv, monkeypatch: pytest.MonkeyPatch) -> None:
    from datetime import timedelta

    from sqlalchemy import update

    from ling.infra.models import Message
    from ling.kernel.context import ContextCompiler
    from ling.ports.config import MemoryPolicy

    window = await consolidate(logged_in, monkeypatch)
    other = await _new_session(logged_in)

    async def render(here: str, limit: int = 3, mode: str = "active"):
        async with session_scope() as db:
            result = await ContextCompiler(db, memory_policy=MemoryPolicy(
                gist_mode=mode, max_injected_memories=limit,
            )).compile(subject_id=logged_in.subject_id, window_id=here, user_text="还记得旧书店外的路灯吗？")
            return "\n".join(m.content for m in result.annotated), result.context_sources

    # The immediate original is already in the conversation.
    immediate, _ = await render(window)
    assert RAW in immediate and GIST not in immediate
    async with session_scope() as db:
        await db.execute(update(Message).where(Message.window_id == window).values(
            created_at=Message.created_at - timedelta(days=7),
        ))
    text, sources = await render(window)
    assert GIST in text and RAW not in text
    assert any(s.startswith("gist:") for s in sources)
    assert GIST not in (await render(other))[0]
    assert GIST not in (await render(window, 0))[0]
    legacy = (await render(window, mode="shadow"))[0]
    assert GIST not in legacy and RAW in legacy


async def test_recent_tool_and_originals(logged_in: TestEnv, monkeypatch: pytest.MonkeyPatch) -> None:
    from datetime import timedelta

    from ling.domains.audience import AudienceSnapshot
    from ling.infra.models import utcnow
    from ling.kernel.memory_tools import recall_experience, recall_memory_lookup

    window = await start(logged_in)
    await submit(logged_in, window, "那家书店的老板也养了一只小猫。")
    payload = await latest()
    router = Router()
    router.result["recent"] = {"topic": {"text": "聊到绕路那天", "refs": ["a"]}, "open_questions": []}
    monkeypatch.setattr(worker, "_MEMORY_ROUTER", router)
    await worker.handle_memory_gist(payload)
    async with session_scope() as db:
        audience = await AudienceSnapshot.freeze(
            db, subject_id=logged_in.subject_id, window_id=window, window_visibility="subject_private",
        )
    sources: set[str] = set()
    result = await recall_memory_lookup({"query": "路灯"}, audience=audience, context_sources=sources)
    assert RAW not in result and GIST in result
    assert any(r.startswith("gist:") for r in sources)
    recent: set[str] = set()
    assert "聊到绕路那天" in await recall_memory_lookup(
        {"query": "后来呢"}, audience=audience, context_sources=recent,
    )
    assert any(ref.startswith("gist_recent:") for ref in recent)
    refs: set[str] = set()
    question = "我形容路灯的原话是什么？"
    original = await recall_experience(
        {"query": "小猫"}, audience=audience, requested_text=question, context_sources=refs,
    )
    assert RAW in original and "养了一只小猫" not in original
    assert sorted(ref.partition(":")[0] for ref in refs) == ["gist_original", "message"]
    mixed_refs: set[str] = set()
    mixed = await recall_experience(
        {"query": "小猫"}, audience=audience, requested_text=question + "另外，书店的老板养了什么？",
        context_sources=mixed_refs,
    )
    assert mixed == original and mixed_refs == refs
    assert RAW not in await recall_experience({"query": "路灯"}, audience=audience)
    assert RAW not in await recall_experience({"query": "路灯"}, audience=audience, allow_originals=False)
    assert RAW not in await recall_experience(
        {"query": "路灯"}, audience=audience, requested_text="彩伞的原话是什么？",
    )
    from ling.domains.memory.gist_store import projections_current

    async with session_scope() as db:
        assert await projections_current(
            db, sources=recent, subject_id=logged_in.subject_id, window_id=window,
        )
        (await db.get_one(MemoryGistBatch, payload["batch_id"])).recent_until = utcnow() - timedelta(minutes=1)
    async with session_scope() as db:
        assert not await projections_current(db, sources=recent, subject_id=logged_in.subject_id, window_id=window)
        assert await projections_current(db, sources=sources, subject_id=logged_in.subject_id, window_id=window)
    assert "聊到绕路那天" not in await recall_memory_lookup({"query": "后来呢"}, audience=audience)


async def test_mute_invalidates_context_and_sharing(logged_in: TestEnv, monkeypatch: pytest.MonkeyPatch) -> None:
    from ling.domains.audience import AudienceSnapshot
    from ling.domains.conversation.context_sources import context_sources_available
    from ling.infra.models import Message
    from ling.kernel.continuity_sharing import _recollection
    from ling.kernel.memory_tools import recall_memory_lookup

    window = await consolidate(logged_in, monkeypatch)
    async with session_scope() as db:
        audience = await AudienceSnapshot.freeze(
            db, subject_id=logged_in.subject_id, window_id=window, window_visibility="subject_private",
        )
        matches = _recollection(365).where(
            MemoryGistBatch.window_id == window, MemoryGistBatch.subject_id == logged_in.subject_id,
        )
        assert (await db.execute(matches)).one().gist == GIST
        key = (await db.scalars(select(MemoryGist.id))).one()
    refs: set[str] = set()
    assert GIST in await recall_memory_lookup({"query": "路灯"}, audience=audience, context_sources=refs)
    async with session_scope() as db:
        db.add(Message(id="derived", text="想到那片街景。", window_id=window, role="actor",
                       context_sources=sorted(refs), sequence=505))
    check = select(Message.id).where(Message.id == "derived", context_sources_available(Message))
    async with session_scope() as db:
        assert await db.scalar(check) == "derived"
    url = f"/v1/memory/gists/{key}"
    assert (await logged_in.client.post(url, json={"revision": 1, "action": "mute"})).status_code == 200
    assert GIST not in await recall_memory_lookup({"query": "路灯"}, audience=audience)
    assert (await logged_in.client.get(url + "?revision=2")).json()["muted"]
    async with session_scope() as db:
        assert not await db.scalar(check)
        assert not (await db.execute(matches)).first()
    assert (await logged_in.client.post(url, json={"revision": 2, "action": "resume"})).status_code == 200
    assert GIST in await recall_memory_lookup({"query": "路灯"}, audience=audience)
    async with session_scope() as db:
        assert not await db.scalar(check)


async def test_restore_marker_clears_uncited_dependency(logged_in: TestEnv, monkeypatch: pytest.MonkeyPatch) -> None:
    from ling.domains.memory.restore_privacy import ForgetState, ForgottenSource
    from ling.infra.models import Message, utcnow
    from ling.kernel.restore_privacy import replay_forgetting

    window = await start(logged_in)
    other = "刚才还遇到了小松。"
    await submit(logged_in, window, other)
    monkeypatch.setattr(worker, "_MEMORY_ROUTER", Router())
    await worker.handle_memory_gist(await latest())
    async with session_scope() as db:
        source = (await db.scalars(select(Message).where(Message.text == other))).one()
        event = (await db.scalars(select(MemoryGist))).one()
        assert source.id not in event.evidence["title"]
        await replay_forgetting(db, ForgetState(sources=[ForgottenSource(
            subject_id=logged_in.subject_id, message_id=source.id, window_id=window,
            turn_id=source.turn_id, forgotten_at=utcnow(),
        )]))
    async with session_scope() as db:
        assert not await db.scalar(select(MemoryGist.id))
        assert not await db.scalar(select(MemoryGistBatch.id))
        assert await db.scalar(select(Message.id).where(Message.text == RAW, Message.memory_hidden_at.is_(None)))


@pytest.mark.parametrize(("source", "candidate"), [
    (RAW, "花了二十分钟去看旧书店旁的灯影。"),
    ("下班后去看水里的路灯。朋友说灯影像银河在眨眼！", "对方说朋友形容“灯影像银河在眨眼”。"),
    ("下午四点才下班，去了书店外看倒影。", "下午四点绕路看倒影。"),
    ("下班专程去旧书店外欣赏积水映出的路灯。", "下班专程去旧书店外欣赏积水映出的路灯！"),
])
async def test_precision_in_gist_gets_compacted_per_event(
    logged_in: TestEnv, monkeypatch: pytest.MonkeyPatch, source: str, candidate: str,
) -> None:
    await _publish(logged_in, {"memory": {"gist_mode": "active"}})
    await submit(logged_in, await _new_session(logged_in), source)
    first = proposal(candidate)
    second = proposal("雨后走路会留意脚下的水光。")["events"][0]
    second["title"]["text"] = "路面上的光"
    first["events"].append(second)
    first["recent"] = {"topic": {"text": "还在聊街景", "refs": ["a"]}, "open_questions": []}

    class Compact(Router):
        async def stream(self, *args, **kwargs):
            self.result = first if not self.calls else {"回忆": GIST, "依据": ["a"]}
            async for item in super().stream(*args, **kwargs):
                yield item

    router = Compact()
    monkeypatch.setattr(worker, "_MEMORY_ROUTER", router)
    await worker.handle_memory_gist(await latest())
    assert len(router.calls) == 2 and router.calls[1]["topic"] == TITLE
    assert router.calls[1]["draft"] == [candidate]
    assert [m["id"] for m in router.calls[1]["messages"]] == ["a"]
    async with session_scope() as db:
        assert set(await db.scalars(select(MemoryGist.gist))) == {GIST, second["gist"][0]["text"]}
        recent = (await db.scalars(select(MemoryGistBatch.recent))).one()
        assert recent and recent["topic"] == "还在聊街景"


def test_compact_shape_and_precision() -> None:
    from ling.domains.memory.gist_proposal import compact_part, needs_compaction

    texts = {"a": "改成明天去桥下，改走东门。"}
    copied = proposal("改成明天去桥下！改走东门")
    prepared = validate_proposal(copied, texts, set(), before_compaction=True)
    assert needs_compaction(prepared.events[0], texts)
    assert not needs_compaction(prepared.events[0])
    with pytest.raises(ValueError, match="copied source"):
        validate_proposal(copied, texts, set())
    assert compact_part({}, {"a"}) is None
    for bad in (
        {"回忆": "只写正文"},
        {"回忆": GIST, "依据": ["a", "a"]},
        {"回忆": GIST, "依据": ["b"]},
        {"回忆": "十点四十七下班去看街景", "依据": ["a"]},
    ):
        with pytest.raises(ValueError):
            compact_part(bad, {"a"})


def test_source_coverage_and_scene() -> None:
    from ling.domains.memory.gist_proposal import needs_compaction

    texts = {"a": "说好周六下午三点一起挑相片。", "b": "改成周日下午四点，周六取消。", "c": "晚安。"}
    event = proposal("一起挑相片的时间改到了周日下午四点。")
    data = event["events"][0]
    data["title"] = {"text": "相片改期", "refs": ["a", "b"]}
    for incomplete in (["a", "c"], ["b"]):
        data["gist"][0]["refs"] = incomplete
        with pytest.raises(ValueError, match="missing source"):
            validate_proposal(event, texts, set())
    data["gist"][0]["text"] = "后来改为周日下午四点挑相片。"
    with pytest.raises(ValueError, match="missing source"):
        validate_proposal(event, texts, set())
    data["gist"][0]["refs"] = ["a", "b"]
    assert validate_proposal(event, texts, set()).events

    old = proposal()
    old["events"][0]["detail"] = {"text": "十点四十七下班，绕路二十分钟。", "refs": ["a"]}
    assert validate_proposal(old, {"a": RAW}, set()).events[0].detail is None
    old["events"][0]["title"]["text"] = "十点四十七下班"
    with pytest.raises(ValueError):
        validate_proposal(old, {"a": RAW}, set())
    assert needs_compaction(validate_proposal(proposal("走了二十分钟去看街景。"), {"a": RAW}, set()).events[0])
    assert validate_proposal(
        proposal("喜欢雨后那条街，水里还有一排路灯。"),
        {"a": "旧书店我都没进去。我喜欢的是雨后那条街，水里还有一排路灯。"}, set(),
    ).events


async def test_empty_delta_preserves_old_event_and_cue_opens_scene(
    logged_in: TestEnv, monkeypatch: pytest.MonkeyPatch,
) -> None:
    from ling.domains.audience import AudienceSnapshot
    from ling.kernel.memory_tools import recall_memory_lookup

    window = await start(logged_in)
    router = Router()
    router.result = proposal("还记得旧书店外雨后的那条街。")
    scene = "水里映着一排路灯。"
    router.result["events"][0]["detail"] = {"text": scene, "refs": ["a"]}
    with monkeypatch.context() as patch:
        patch.setattr(worker, "_MEMORY_ROUTER", router)
        await worker.handle_memory_gist(await latest())
    async with session_scope() as db:
        key = (await db.scalars(select(MemoryGist.id))).one()
    await submit(logged_in, window, "晚安。")
    router.result = {"recent": None, "events": []}
    monkeypatch.setattr(worker, "_MEMORY_ROUTER", router)
    await worker.handle_memory_gist(await latest())
    async with session_scope() as db:
        assert (await db.scalars(select(MemoryGist.id))).all() == [key]
        audience = await AudienceSnapshot.freeze(
            db, subject_id=logged_in.subject_id, window_id=window, window_visibility="subject_private",
        )
    simple = await recall_memory_lookup({"query": "旧书店"}, audience=audience)
    assert "那条街" in simple and scene not in simple
    match = await recall_memory_lookup({"query": "就是水里那一排。"}, audience=audience)
    assert scene in match and RAW not in match


@pytest.mark.parametrize("invalidate", [False, True])
async def test_final_request_and_revision_change_before_delivery(
    logged_in: TestEnv, monkeypatch: pytest.MonkeyPatch, invalidate: bool,
) -> None:
    from datetime import timedelta

    from sqlalchemy import update

    from ling.infra.models import Message
    from tests.integration.test_conversation_choices import model_outputs

    window = await consolidate(logged_in, monkeypatch)
    async with session_scope() as db:
        await db.execute(update(Message).where(Message.window_id == window).values(
            created_at=Message.created_at - timedelta(days=7),
        ))
    reply = "我还记得那排灯映在水里。"
    model_outputs(monkeypatch, logged_in, [reply])
    live = logged_in.app.state.router
    original = live.stream
    prompts = []

    async def inspect(config, *, profile, messages, **kwargs):
        if profile == "dialogue.fast":
            prompts.append("\n".join(m.content for m in messages))
            if invalidate:
                async with session_scope() as db:
                    await db.execute(update(MemoryGistBatch).values(version=2, processed=2))
        async for event in original(config, profile=profile, messages=messages, **kwargs):
            yield event

    monkeypatch.setattr(live, "stream", inspect)
    response = await logged_in.client.post(f"/v1/sessions/{window}/turns", json={
        "client_turn_id": uuid.uuid4().hex, "text": "还记得旧书店外的路灯吗？",
    })
    events = await read_sse(response)
    assert prompts and GIST in prompts[-1] and RAW not in prompts[-1]
    assert any(event == "turn.completed" for event, _ in events)
    assert (reply in json.dumps(events, ensure_ascii=False)) is not invalidate
    async with session_scope() as db:
        assert bool(await db.scalar(select(Message.id).where(Message.text == reply))) is not invalidate


async def test_requested_quote_keeps_dependency_after_reply(
    logged_in: TestEnv, monkeypatch: pytest.MonkeyPatch,
) -> None:
    from datetime import timedelta

    from sqlalchemy import update

    from ling.domains.conversation.context_sources import context_sources_available
    from ling.infra.models import Message, utcnow
    from ling.kernel.context import ContextCompiler
    from ling.ports.config import MemoryPolicy

    window = await consolidate(logged_in, monkeypatch)
    async with session_scope() as db:
        await db.execute(update(Message).where(Message.window_id == window).values(
            created_at=Message.created_at - timedelta(days=7),
        ))
        source = (await db.scalars(select(Message.id).where(Message.text == RAW))).one()
    async with session_scope() as db:
        compiled = await ContextCompiler(db, memory_policy=MemoryPolicy(gist_mode="active")).compile(
            subject_id=logged_in.subject_id, window_id=window, user_text="我形容路灯的原话是什么？",
        )
        assert compiled.experience and any(it["text"] == RAW for it in compiled.experience.items)
        assert f"message:{source}" in compiled.context_sources
        assert compiled.experience.projection and compiled.experience.projection in compiled.context_sources
    from tests.integration.test_conversation_choices import model_outputs

    model_outputs(monkeypatch, logged_in, [f"你当时说「{RAW}」"])
    response = await logged_in.client.post(f"/v1/sessions/{window}/turns", json={
        "client_turn_id": uuid.uuid4().hex, "text": "我最早说路灯的原话是什么？",
    })
    events = await read_sse(response)
    assert RAW in json.dumps(events, ensure_ascii=False)
    async with session_scope() as db:
        actor = (await db.scalars(select(Message).where(
            Message.window_id == window, Message.role == "actor",
        ).order_by(Message.sequence.desc()).limit(1))).one()
        assert RAW in actor.text and f"message:{source}" in actor.context_sources
        from ling.domains.memory.gist_store import projections_current

        assert compiled.experience.projection in actor.context_sources
        args = dict(sources=actor.context_sources, subject_id=logged_in.subject_id, window_id=window)
        assert await projections_current(db, **args)
        check = select(Message.id).where(Message.id == actor.id, context_sources_available(Message))
        assert not await db.scalar(check)
        # An ordinary local reply is reusable while its source is visible.
        actor.context_sources = [f"message:{source}"]
        await db.flush()
        assert await db.scalar(check)
        (await db.get_one(Message, source)).retracted_at = utcnow()
    async with session_scope() as db:
        assert not await projections_current(db, **args)
        assert not await db.scalar(check)


async def test_zero_budget_hides_history_dependent_on_gist(
    logged_in: TestEnv, monkeypatch: pytest.MonkeyPatch,
) -> None:
    from ling.domains.conversation.context_sources import context_sources_available
    from ling.infra.models import Message

    window = await consolidate(logged_in, monkeypatch)
    async with session_scope() as db:
        batch = (await db.scalars(select(MemoryGistBatch))).one()
        db.add(Message(id="old-reply", window_id=window, role="actor", sequence=303, text="远处的灯",
                       context_sources=[f"gist:{batch.id}:{batch.version}"]))
    visible = select(Message.id).where(Message.id == "old-reply", context_sources_available(Message))
    async with session_scope() as db:
        assert await db.scalar(visible)
    await _publish(logged_in, {"memory": {"max_injected_memories": 0}})
    async with session_scope() as db:
        assert not await db.scalar(visible)
