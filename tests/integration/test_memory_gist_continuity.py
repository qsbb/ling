"""Exercise scope before search, during consolidation and before final delivery."""

import pytest
from sqlalchemy import select

from ling import worker
from ling.domains.audience import AudienceSnapshot
from ling.domains.awareness.service import AwarenessService, IsolationMode
from ling.domains.consent.service import ConsentService
from ling.domains.conversation.service import PLATFORM_MESSAGE_ID_SCOPE
from ling.domains.memory.gist_store import projections_current, schedule
from ling.infra.db import session_scope
from ling.infra.models import (
    IdempotencyKey,
    MemoryEpisode,
    MemoryGist,
    MemoryGistBatch,
    Message,
    Window,
)
from ling.kernel.context import ContextCompiler
from ling.kernel.memory_tools import recall_memory_lookup
from ling.ports.config import MemoryPolicy
from tests.integration.conftest import TestEnv
from tests.integration.test_memory_gists import (
    GIST,
    RAW,
    Router,
    consolidate,
    latest,
    start,
    submit,
)
from tests.integration.test_memory_policy import _new_session

pytestmark = pytest.mark.w0_web


async def test_authorized_continuity_and_revocation(logged_in: TestEnv, monkeypatch: pytest.MonkeyPatch):
    subject = logged_in.subject_id
    origin = await consolidate(logged_in, monkeypatch)
    target = await _new_session(logged_in)
    async with session_scope() as db:
        event = (await db.scalars(select(MemoryGist))).one()
        event.detail = "雨后街上的灯光还照着一把蓝伞。"
        batch = await db.get_one(MemoryGistBatch, event.batch_id)
        batch.recent = {"topic": "这会儿在看路灯", "questions": ["要回去吗？"], "refs": batch.message_ids}
        batch.recent_until = batch.valid_until
        await ConsentService(db).grant(subject_id=subject, scope="memory.cross_device")

    async def render():
        async with session_scope() as db:
            context = await ContextCompiler(db, memory_policy=MemoryPolicy(gist_mode="active")).compile(
                subject_id=subject, window_id=target, user_text="还记得旧书店外雨后街上的路灯吗？",
            )
            return "\n".join(m.content for m in context.annotated), context.context_sources

    async def current(refs):
        async with session_scope() as db:
            return await projections_current(db, sources=refs, subject_id=subject, window_id=target)

    assert GIST not in (await render())[0]
    async with session_scope() as db:
        await AwarenessService(db).set_mode(subject, IsolationMode.continuous)
    text, refs = await render()
    assert GIST in text and RAW not in text and "蓝伞" not in text and "要回去吗" not in text
    assert any(ref.startswith("gist:") and ref.count(":") == 3 for ref in refs)
    assert await current(refs)
    async with session_scope() as db:
        await ConsentService(db).revoke(subject_id=subject, scope="memory.cross_device")
    assert not await current(refs) and GIST not in (await render())[0]
    async with session_scope() as db:
        await ConsentService(db).grant(subject_id=subject, scope="memory.cross_device")
    assert not await current(refs) and GIST in (await render())[0]
    async with session_scope() as db:
        (await db.get_one(Window, origin)).platform_identity = "detached"
    assert GIST not in (await render())[0]


class Group:
    connector_id = "onebot"
    instance_id = "demo"
    configured_account_id = "100200300"
    grants = frozenset({"p1", "p2"})

    async def whole_group_history(self, ref):
        assert ref == "demo:group:600"
        return self.grants


async def _group_inputs(logged_in: TestEnv):
    subject = logged_in.subject_id
    window = await start(logged_in)
    await submit(logged_in, window, "今天街口的店开门了。")
    other = await _new_session(logged_in)
    policy = MemoryPolicy(gist_mode="active", shared_events="enabled")
    async with session_scope() as db:
        old = (await db.scalars(select(MemoryGistBatch))).one()
        await db.delete(old)
        group = await db.get_one(Window, window)
        group.channel, group.origin_status = "onebot", "unknown"
        group.visibility = "group_scope"
        group.platform_account_ref = Group.configured_account_id
        group.connector_window_ref = "demo:group:600"
        (await db.get_one(Window, other)).visibility = "group_scope"
        sources = (await db.scalars(select(Message).where(
            Message.window_id == window, Message.role == "user",
        ).order_by(Message.sequence))).all()
        ids = frozenset(m.id for m in sources)
        assert len(ids) == 2
        for i, source in enumerate(sources, start=1):
            source.sender_subject_id = subject
            ep = (await db.scalars(select(MemoryEpisode).where(MemoryEpisode.source_message_id == source.id))).one()
            ep.source_visibility = ep.visibility = "group_scope"
            db.add(IdempotencyKey(id=f"key{i}", scope=PLATFORM_MESSAGE_ID_SCOPE, key=source.id, result_ref=f"p{i}"))
            assert not await schedule(db, window=group, subject_id=subject, source=source, reply=None, policy=policy)
            assert await schedule(
                db, window=group, subject_id=subject, source=source, reply=None, policy=policy, group_sources=ids,
            )
    return window, other, sources, ids, policy


async def test_whole_group_requires_every_input(logged_in: TestEnv, monkeypatch: pytest.MonkeyPatch):
    subject = logged_in.subject_id
    window, other, sources, ids, policy = await _group_inputs(logged_in)
    connector = Group()

    async def resolve(_):
        return connector

    router = Router()
    monkeypatch.setattr(worker, "_connector_for_window", resolve)
    monkeypatch.setattr(worker, "_MEMORY_ROUTER", router)
    payload = await latest()
    connector.grants = frozenset({"p1"})
    await worker.handle_memory_gist(payload)
    assert not router.calls
    connector.grants = Group.grants
    await worker.handle_memory_gist(payload)
    assert len(router.calls) == 1

    async def ask(target, allowed):
        async with session_scope() as db:
            audience = await AudienceSnapshot.freeze(
                db, subject_id=subject, window_id=target, window_visibility="group_scope",
                whole_group_source_ids=allowed,
            )
        refs: set[str] = set()
        value = await recall_memory_lookup({"query": "路灯"}, audience=audience, context_sources=refs)
        return value, refs

    value, refs = await ask(window, ids)
    assert GIST in value and RAW not in value and any(s.startswith("gist:") for s in refs)
    assert GIST not in (await ask(other, ids))[0]
    partial = frozenset({sources[0].id})
    assert GIST not in (await ask(window, partial))[0]
    async with session_scope() as db:
        arguments = dict(sources=refs, subject_id=subject, window_id=window)
        assert await projections_current(db, **arguments, group_sources=ids)
        assert not await projections_current(db, **arguments, group_sources=partial)
    assert (await logged_in.client.get("/v1/memory/gists")).json()["items"] == []
    from datetime import timedelta

    from sqlalchemy import update

    from ling.ports.channel import GroupHistoryAccess

    async with session_scope() as db:
        await db.execute(update(Message).where(Message.window_id == window).values(
            created_at=Message.created_at - timedelta(days=7),
        ))

    async def compile_for_group(allowed, question="旧书店外的路灯还记得吗？"):
        async with session_scope() as db:
            context = await ContextCompiler(
                db, memory_policy=policy,
                group_history=GroupHistoryAccess(window_id=window, source_ids=allowed, provider=connector),
            ).compile(subject_id=subject, window_id=window, user_text=question)
        return "\n".join(m.content for m in context.annotated), context.context_sources

    text, refs = await compile_for_group(ids)
    assert GIST in text and RAW not in text and any(ref.startswith("gist:") for ref in refs)
    assert GIST not in (await compile_for_group(partial))[0]
    question = "我形容路灯的原话是什么？"
    quote, quote_refs = await compile_for_group(ids, question)
    assert RAW in quote and any(ref.startswith("gist_original:") for ref in quote_refs)
    missing = ids - {next(m.id for m in sources if m.text == RAW)}
    assert RAW not in (await compile_for_group(missing, question))[0]
    async with session_scope() as db:
        args = dict(sources=quote_refs, subject_id=subject, window_id=window)
        assert await projections_current(db, **args, group_sources=ids)
        assert not await projections_current(db, **args, group_sources=missing)
        assert not await projections_current(db, **args)
    async with session_scope() as db:
        (await db.get_one(Window, window)).connector_window_ref = "demo:group:601"
    assert GIST not in (await ask(window, ids))[0]


async def test_real_private_binding_crosses_only_as_gist_and_is_rechecked(
    logged_in: TestEnv, monkeypatch: pytest.MonkeyPatch,
) -> None:
    from ling.infra.models import ActorAccount, MemoryRow, utcnow
    from tests.integration.test_independent_activity import _base
    from tests.integration.test_memory_policy import _publish

    subject = logged_in.subject_id
    source = "我喜欢青桐街那家旧书店，尤其是下雨时门前的那排路灯。"
    _, origin = await _base(logged_in, monkeypatch, fact=source)
    target = await _new_session(logged_in)
    await _publish(logged_in, {"memory": {"gist_mode": "active"}})
    refresh = await logged_in.client.post("/v1/memory/gists/refresh", json={"action": "history"})
    assert refresh.json()["queued"] == 1
    router = Router()
    router.result["events"][0]["gist"][0]["text"] = "雨中书店外的灯光很有印象。"
    monkeypatch.setattr(worker, "_MEMORY_ROUTER", router)
    await worker.handle_memory_gist(await latest())
    async with session_scope() as db:
        gist = (await db.scalars(select(MemoryGist))).one()
        batch = await db.get_one(MemoryGistBatch, gist.batch_id)
        account_id = batch.basis["binding"]["login"]
        assertion = await db.scalar(select(MemoryRow).where(MemoryRow.source_window_id == origin))
        assert assertion is not None and "青桐街" in assertion.text
        await AwarenessService(db).set_mode(subject, IsolationMode.continuous)

    async def ask(here: str):
        async with session_scope() as db:
            audience = await AudienceSnapshot.freeze(
                db, subject_id=subject, window_id=here, window_visibility="subject_private",
            )
        refs: set[str] = set()
        value = await recall_memory_lookup({"query": "青桐街旧书店外的灯光"}, audience=audience, context_sources=refs)
        return value, refs

    local, own = await ask(origin)
    assert gist.gist in local and "青桐街" in local
    remote, _ = await ask(target)
    assert gist.gist not in remote and "青桐街" not in remote
    async with session_scope() as db:
        await ConsentService(db).grant(subject_id=subject, scope="memory.cross_device")
    remote, _ = await ask(target)
    assert gist.gist not in remote and "青桐街" not in remote
    # The general grant alone cannot enroll a newly verified platform account.
    route = "/v1/consents/private-continuity"
    options = (await logged_in.client.get(route, params={"target": target})).json()
    source = next(item for item in options["sources"] if item["id"] == origin)
    consent = await logged_in.client.put(route, json={
        "source": origin, "target": target, "preview": source["preview"], "enabled": True,
    })
    assert consent.status_code == 200, consent.text
    remote, refs = await ask(target)
    assert gist.gist in remote and "青桐街" not in remote
    assert any(ref.startswith("gist:") for ref in refs)
    async with session_scope() as db:
        assert await projections_current(db, sources=refs, subject_id=subject, window_id=target)
        assert await projections_current(db, sources=own, subject_id=subject, window_id=origin)
        (await db.get_one(ActorAccount, account_id)).revoked_at = utcnow()
    async with session_scope() as db:
        assert not await projections_current(db, sources=refs, subject_id=subject, window_id=target)
        assert not await projections_current(db, sources=own, subject_id=subject, window_id=origin)
    assert gist.gist not in (await ask(origin))[0]
    assert gist.gist not in (await ask(target))[0]
    assert (await logged_in.client.get("/v1/memory/gists")).json()["total"] == 0
    async with session_scope() as db:
        (await db.get_one(ActorAccount, account_id)).revoked_at = None
    assert gist.gist not in (await ask(target))[0]


@pytest.mark.parametrize("withdraw", [
    "never", "before_first", "between", "voice", "before_speech", "during_claim", "during_speech",
])
async def test_each_poll_part_requires_all_inputs(
    logged_in: TestEnv, monkeypatch: pytest.MonkeyPatch, withdraw: str,
) -> None:
    import asyncio
    from types import SimpleNamespace

    from ling.capabilities import chunking
    from ling.contracts.v1 import Origin
    from ling.infra.models import DeliveryReceiptRow, Turn
    from ling.kernel.turn import StagedReply, TurnCoordinator, TurnStreamEvent
    from tests.integration.conftest import publish_group_reply_delivery
    from tests.integration.test_speech_reply_wiring import (
        SPEAK,
        FakeConnector,
        FakeTts,
        _audio,
        _bind_tts,
        _config,
        _give_voice,
    )

    class Peer(Group, FakeConnector):
        async def send(self, message):
            receipt = await super().send(message)
            if withdraw == "between":
                self.grants = frozenset({"p1"})
            return receipt

    window, _, sources, ids, _ = await _group_inputs(logged_in)
    await publish_group_reply_delivery(logged_in, enabled=True)
    connector = Peer()
    speech = withdraw in {"voice", "before_speech", "during_claim", "during_speech"}
    if withdraw == "during_claim":
        from ling.domains.speech.orchestration import SpeechOrchestrator

        claim = SpeechOrchestrator._claim

        async def revoke_during_reservation(self, request):
            result = await claim(self, request)
            connector.grants = frozenset({"p1"})
            return result

        monkeypatch.setattr(SpeechOrchestrator, "_claim", revoke_during_reservation)

    class Provider(FakeTts):
        async def synthesize(self, request, *, call):
            async for event in super().synthesize(request, call=call):
                if withdraw == "during_speech":
                    connector.grants = frozenset({"p1"})
                yield event

    provider = Provider()
    if speech:
        _bind_tts(monkeypatch, provider)
        _give_voice(monkeypatch)

    async def resolve(_):
        return connector

    monkeypatch.setattr(worker, "_connector_for_window", resolve)
    monkeypatch.setattr(chunking, "PART_DELAY_SECONDS", 0)
    monkeypatch.setattr(worker, "_MEMORY_ROUTER", Router())
    await worker.handle_memory_gist(await latest())
    first, last = "我还有些印象。", "看的是水里的灯影。"

    async def stage(self, *, turn_id, group_history, **kwargs):
        # B is not the current speaker's target or a cited phrase. The model
        # did read it during consolidation, so withdrawing B must still count.
        assert group_history and group_history.source_ids == ids
        async with session_scope() as db:
            audience = await AudienceSnapshot.freeze(
                db, subject_id=logged_in.subject_id, window_id=window, window_visibility="group_scope",
                whole_group_source_ids=group_history.source_ids,
            )
            turn = await db.get_one(Turn, turn_id)
            turn.state = "completed"
            attempt = turn.attempt
        refs: set[str] = set()
        reply = await recall_memory_lookup({"query": "路灯"}, audience=audience, context_sources=refs)
        assert GIST in reply and any(r.startswith("gist:") for r in refs)
        assert f"message:{sources[1].id}" not in refs
        if withdraw in {"before_first", "before_speech"}:
            connector.grants = frozenset({"p1"})
        draft = StagedReply(
            text=f"{SPEAK} {last}" if speech else first + "\n" + last,
            attempt=attempt, model_label=None, origin=Origin.model_inference,
            context_sources=tuple(refs), chose_voice=False,
        )
        queue = asyncio.Queue()
        queue.put_nowait(TurnStreamEvent(event="turn.completed", data={"state": "completed", "staged_reply": draft}))
        queue.put_nowait(None)
        return queue

    monkeypatch.setattr(TurnCoordinator, "run_turn", stage)
    result = SimpleNamespace(
        decision="replied", batch_text="路灯还记得吗？", target_message_id=sources[0].id,
        # Both messages were read in this batch, even though the reply targets only the first.
        diagnostic_candidates=tuple(m.id for m in sources),
        speaker_subject_id=logged_in.subject_id,
    )
    evidence = worker._GroupReplyEvidence()
    async with session_scope() as db:
        ok, reason = await worker._reply_in_group_window(
            session=db, config=await _config(db), window=await db.get_one(Window, window),
            result=result, evidence=evidence,
        )
    if speech:
        permitted = withdraw in {"voice", "during_speech"}
        assert provider.calls == int(permitted) and provider.texts == ([last] if permitted else [])
        assert ok == (withdraw == "voice"), reason
        assert len(connector.sent) == int(ok)
        if ok:
            assert _audio(connector.sent[0])
        assert evidence.reason == ("delivery_confirmed" if ok else "delivery_not_confirmed")
        return
    expected = {"never": [first, last], "before_first": [], "between": [first]}[withdraw]
    assert [message.text for message in connector.sent] == expected, reason
    assert evidence.reason == {
        "never": "delivery_confirmed", "before_first": "delivery_not_confirmed", "between": "delivery_partial",
    }[withdraw], (evidence, reason)
    assert ok == (withdraw == "never")
    assert evidence.parts_sent == len(expected) and evidence.parts_total == 2
    async with session_scope() as db:
        receipts = list(await db.scalars(select(DeliveryReceiptRow.platform_message_id).where(
            DeliveryReceiptRow.state == "delivered",
        )))
        assert sorted(receipts) == [f"pm_{n + 1}" for n in range(len(expected))]
        actor = await db.scalar(select(Message).where(Message.turn_id == evidence.turn_id, Message.role == "actor"))
        if expected:
            assert actor and actor.text == "\n".join(expected) and actor.delivery_confirmed_at
        else:
            assert actor is None
