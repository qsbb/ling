"""Authorize an original once; the production outline/draft/dispatch never borrows another chat."""

from __future__ import annotations

import asyncio
import json
from dataclasses import replace
from datetime import timedelta

import pytest
from sqlalchemy import delete, select

from ling import worker
from ling.api.deps import get_settings_dep
from ling.api.routes import agenda_original_expression as routes
from ling.domains.agenda import observation_sources
from ling.domains.agenda.observation import Observation, ObservedFact, OfferedFact
from ling.domains.consent.service import ConsentService
from ling.infra.db import session_scope
from ling.infra.models import (
    ActorAccount,
    AgendaOriginalExpressionRow,
    ConnectorInstance,
    Message,
    OutboxEvent,
    ProactiveOpportunity,
    Window,
)
from ling.kernel import scheduled_contact
from ling.models.router import StreamOutcome
from ling.ports.model import ModelChunk
from tests.integration.test_life_schedule_worker import ACTOR, TOMORROW
from tests.integration.test_life_timeline import _create_member, _login, _member_client
from tests.integration.test_proactive_dispatch import _Connector
from tests.integration.test_scheduled_contact import (
    EVENING,
    START,
    Router,
    _clock,
    _plan,
    _prepare,
    _sent,
    contact_material,
)

pytestmark = pytest.mark.w0_web
ROUTE = "/v1/life/original-expressions"
IDEA = "我想做本小册子，只写街上的声音。"
SECRET = "另一窗口私下给的秘密线索，不应决定给谁发或何时发。"
WORDING = "我最近想做本小册子，专门写街上的声音。"
END = START + timedelta(minutes=20)


async def _environment(logged_in, monkeypatch, *, onebot=False, include_foreign=True):
    await _prepare(logged_in, monkeypatch)
    settings = replace(logged_in.settings, autonomous_life_enabled=True)
    monkeypatch.setattr(worker, "get_settings", lambda: settings)
    monkeypatch.setattr(scheduled_contact, "get_settings", lambda: settings)
    monkeypatch.setattr(routes, "utcnow", lambda: EVENING)
    monkeypatch.setitem(logged_in.app.dependency_overrides, get_settings_dep, lambda: settings)

    async def observe(_db, *, audience="actor", **_kwargs):
        assert audience == "actor"
        facts = (ObservedFact("f1", "other_chat", OfferedFact(
            "foreign_private", ACTOR, "state", "r1", text=SECRET,
        )),) if include_foreign else ()
        return Observation(facts, stamp="mixed_same")

    monkeypatch.setattr(observation_sources, "observe_agenda", observe)
    async with session_scope() as db:
        await db.execute(delete(Message).where(Message.window_id == "b"))
        if onebot:
            db.add(ConnectorInstance(scope="onebot", instance_id="origtest", display_name="synthetic"))
            db.add(ActorAccount(
                id="actorfriend", connector_instance="qa", external_account_id="8123",
                subject_id="friend", proof="proven",
            ))
            window = await db.get_one(Window, "b")
            window.channel = "onebot"
            window.connector_window_ref = "qa:private:8123"
            window.platform_account_ref = "2345"
            window.origin_status = "known"
            window.origin_scope = "onebot"
            window.origin_instance_id = "origtest"
    return settings


def _body(*, subject="friend", window="b"):
    return {
        "subject_id": subject, "window_id": window,
        "original_text": IDEA, "confirm": "independent_original_for_this_private_window",
        "starts_at": START.isoformat(), "expires_at": END.isoformat(),
    }


async def _approve(logged_in):
    response = await logged_in.client.post(ROUTE, json=_body())
    assert response.status_code == 201, response.text
    return response.json()["id"]


async def _collect():
    async with session_scope() as db:
        await scheduled_contact.collect_independent_contact_opportunities(
            db, settings=scheduled_contact.get_settings(), now=START,
        )
        return list(await db.scalars(select(ProactiveOpportunity)))


async def test_pending_approvals_recheck_only_unregistered_opportunities(logged_in, monkeypatch):
    await _environment(logged_in, monkeypatch)
    for i in range(32):
        response = await logged_in.client.post(ROUTE, json={**_body(), "original_text": f"我想记下第{i}种花的样子。"})
        assert response.status_code == 201
    extra = await logged_in.client.post(ROUTE, json=_body())
    assert extra.status_code == 422
    assert "已到上限" in extra.text

    rows = await _collect()
    assert len(rows) == 32
    assert {r.target_window_id for r in rows} == {"b"}
    lookups = []
    resolve = scheduled_contact.original_expression_recipient

    async def track(*args, **kwargs):
        lookups.append(kwargs["window_id"])
        return await resolve(*args, **kwargs)

    monkeypatch.setattr(scheduled_contact, "original_expression_recipient", track)
    assert {r.id for r in await _collect()} == {r.id for r in rows}
    assert not lookups

    # A newly approved expression among 31 known ones still needs a fresh
    # ownership and consent check. Its authorization is not a send receipt.
    proof = response.json()["id"]
    assert (await logged_in.client.delete(f"{ROUTE}/{proof}")).status_code == 200
    new_proof = await _approve(logged_in)
    lookups.clear()
    fresh = [r for r in await _collect() if r.id not in {old.id for old in rows}]
    assert lookups == ["b"]
    assert len(fresh) == 1 and new_proof in fresh[0].reason
    assert fresh[0].state == "candidate"
    assert not await _sent()


async def _outline(monkeypatch, *, negative=None, private_trigger=True):
    model = Router()

    def schedule(snapshot, people):
        ctx = snapshot["life"]
        assert IDEA not in str(ctx.get("topics", {}))
        appears = any(fact.get("text") == SECRET for fact in ctx.get("facts", []))
        assert appears == private_trigger
        if not appears:
            return {"decision": "keep", "items": []}
        # Try to exploit the mixed outline. Controlled forged alias must not be
        # useful even when the unrelated private stimulus is present.
        who = next(alias for alias, card in people.items() if card.get("称呼") == "小雨")
        refs = [next(f["id"] for f in ctx["facts"] if f.get("text") == SECRET)]
        return {"decision": "revise", "items": [{
            "op": "consider_contact", "to": who, "about": "t999", "based_on": refs,
            "because": SECRET, "reconsider_if": "看自己是否愿意说",
            "window": [START.isoformat(), END.isoformat()],
        }]}

    model.schedule = schedule
    monkeypatch.setattr(worker, "_MEMORY_ROUTER", model)
    await _plan()
    assert model.plans
    async with session_scope() as db:
        assert not list(await db.scalars(select(ProactiveOpportunity)))
    if negative:
        return None
    action, = await _collect()
    info = json.loads(action.reason)
    assert action.target_window_id == "b" and action.not_before == START
    assert info["v"] == 3 and info["facts"] == [] and SECRET not in action.reason
    return action.id


class _OriginalRouter:
    def __init__(self, before_words=None, *, pass_choice=False, original=IDEA, wording=WORDING):
        self.calls = []
        self.before_words = before_words
        self.pass_choice = pass_choice
        self.original = original
        self.wording = wording

    async def stream(self, _config, *, messages, profile, tools=(), allow_fallback=False, **_kwargs):
        context = contact_material(messages)
        if context is None:
            assert profile == "dialogue.fast" and tools == () and not allow_fallback
            context = json.loads(messages[-1].content)
        else:
            assert not tools and not any(m.role == "user" for m in messages)
        self.calls.append((context, "\n".join(message.content for message in messages)))
        if context.get("mode") == "contact":
            assert context["releasable_topic"]["text"] == self.original
            answer = {"decision": "draft", "ref": "c1", "based_on": [], "reason": "现在可说", "topic": "s1"}
            if self.pass_choice:
                answer = {"decision": "pass", "ref": "c1", "based_on": [], "reason": "选择不说"}
            if self.before_words is not None:
                await self.before_words()
        else:
            assert context["topic_kind"] == "new_original_expression"
            answer = self.wording
        text = answer if isinstance(answer, str) else json.dumps(answer, ensure_ascii=False)
        yield ModelChunk(delta=text), StreamOutcome()
        yield ModelChunk(done=True, finish_reason="stop"), StreamOutcome(text=text)


@pytest.mark.parametrize(("private_trigger", "pass_choice"), [(False, False), (True, False), (True, True)])
async def test_first_private_expression_uses_owner_approval_then_existing_scheduled_worker(
    logged_in, monkeypatch, private_trigger, pass_choice,
):
    await _environment(logged_in, monkeypatch, include_foreign=private_trigger)
    proof = await _approve(logged_in)
    assert await _approve(logged_in) == proof
    action = await _outline(monkeypatch, private_trigger=private_trigger)
    model = _OriginalRouter(pass_choice=pass_choice)
    monkeypatch.setattr(worker, "_MEMORY_ROUTER", model)
    _clock(monkeypatch, START)
    await worker.handle_scheduled_contact({})
    await worker.handle_scheduled_contact({})
    if pass_choice:
        assert len(model.calls) == 1 and not await _sent()
        return
    [(internal, actor_prompt), (recipient, single_recipient_prompt)] = model.calls
    assert SECRET not in actor_prompt and internal.get("releasable_topic", {}).get("text") == IDEA
    assert recipient["topic"] == IDEA
    assert IDEA in single_recipient_prompt and "第一次提起自己的想法" in single_recipient_prompt
    assert all(value not in single_recipient_prompt for value in (SECRET, proof, action, "甲私聊原文"))
    assert await _sent() == [("b", WORDING)]


async def test_secret_without_original_approval_never_registers_contact(logged_in, monkeypatch):
    await _environment(logged_in, monkeypatch)
    await _outline(monkeypatch, negative="unapproved")
    assert not await _collect()
    assert not await _sent()


@pytest.mark.parametrize("far_future", [False, True])
async def test_owner_may_allow_a_short_original_for_an_exact_open_or_long_future_interval(
    logged_in, monkeypatch, far_future,
):
    await _environment(logged_in, monkeypatch)
    monkeypatch.setattr(routes, "utcnow", lambda: START)
    begins = START + (timedelta(days=8, seconds=14) if far_future else timedelta(seconds=-7))
    ends = begins + (timedelta(days=4) if far_future else timedelta(minutes=9, seconds=28))
    body = {**_body(), "original_text": "想你", "starts_at": begins.isoformat(), "expires_at": ends.isoformat()}
    assert (await logged_in.client.post(ROUTE, json={**body, "original_text": "  "})).status_code == 422
    assert (await logged_in.client.post(ROUTE, json={**body, "expires_at": body["starts_at"]})).status_code == 422
    assert (await logged_in.client.post(ROUTE, json={
        **body, "starts_at": (START - timedelta(minutes=2)).isoformat(),
        "expires_at": (START - timedelta(minutes=1)).isoformat(),
    })).status_code == 422
    granted = await logged_in.client.post(ROUTE, json=body)
    assert granted.status_code == 201, granted.text
    async with session_scope() as db:
        assert not await db.scalar(select(ProactiveOpportunity.id))
        wake = await db.scalar(select(OutboxEvent).where(OutboxEvent.topic == "proactive.scheduled"))
        assert wake is not None and wake.available_at == max(START, begins) and wake.payload == {}
        assert not await db.scalar(select(OutboxEvent.id).where(OutboxEvent.topic == "schedule.observation-replan"))
    model = _OriginalRouter(original="想你", wording="我有点想你。")
    monkeypatch.setattr(worker, "_MEMORY_ROUTER", model)
    if far_future:
        _clock(monkeypatch, begins - timedelta(microseconds=1))
        assert not await worker.claim_next_outbox_event(only_topic="proactive.scheduled")
        assert not model.calls
    _clock(monkeypatch, max(START, begins))
    claim = await worker.claim_next_outbox_event(only_topic="proactive.scheduled")
    assert claim and await worker._run_claim(claim)
    await worker.handle_scheduled_contact({})
    assert len(model.calls) == 2
    assert await _sent() == [("b", "我有点想你。")]
    async with session_scope() as db:
        [candidate] = list(await db.scalars(select(ProactiveOpportunity)))
        assert (candidate.not_before, candidate.expires_at) == (begins, ends)


async def test_only_owner_can_authorize_existing_private_recipient_and_native_text(logged_in, monkeypatch):
    await _environment(logged_in, monkeypatch)
    for unauthorized in (_body(subject="group", window="d"), _body(subject="unapproved", window="c")):
        assert (await logged_in.client.post(ROUTE, json=unauthorized)).status_code == 422
    assert (await logged_in.client.post(ROUTE, json={**_body(), "source_note": "foreign-note"})).status_code == 422
    await _create_member()
    async with _member_client(logged_in) as guest:
        await _login(guest)
        assert (await guest.post(ROUTE, json=_body())).status_code == 403
        assert (await guest.get(ROUTE)).status_code == 403


@pytest.mark.parametrize("change", ["owner_revoke", "exact_source_change", "recipient_consent_revoke"])
async def test_source_or_permission_change_after_actor_choice_prevents_recipient_call(
    logged_in, monkeypatch, change,
):
    await _environment(logged_in, monkeypatch)
    proof = await _approve(logged_in)
    action = await _outline(monkeypatch)

    async def revoke():
        if change == "owner_revoke":
            assert (await logged_in.client.delete(f"{ROUTE}/{proof}")).status_code == 200
        else:
            async with session_scope() as db:
                if change == "recipient_consent_revoke":
                    await ConsentService(db).revoke(subject_id="friend", scope="proactive_contact")
                else:
                    row = await db.get_one(AgendaOriginalExpressionRow, proof)
                    row.approved_text = IDEA + " "

    model = _OriginalRouter(before_words=revoke)
    monkeypatch.setattr(worker, "_MEMORY_ROUTER", model)
    _clock(monkeypatch, START)
    await worker.handle_scheduled_contact({})
    assert len(model.calls) == 1 and not await _sent()
    async with session_scope() as db:
        row = await db.get_one(ProactiveOpportunity, action)
        assert row.draft_text is None and row.delivery_operation_id is None


async def test_revoke_erases_unsubmitted_draft_and_fresh_grant_cannot_resurrect(logged_in, monkeypatch):
    await _environment(logged_in, monkeypatch)
    old = await _approve(logged_in)
    action = await _outline(monkeypatch)
    model = _OriginalRouter()
    monkeypatch.setattr(worker, "_MEMORY_ROUTER", model)
    _clock(monkeypatch, START)
    await worker.handle_proactive_draft({})
    assert len(model.calls) == 2
    assert (await logged_in.client.delete(f"{ROUTE}/{old}")).json()["original_text"] is None
    renewed = await _approve(logged_in)
    assert renewed != old
    async with session_scope() as db:
        await scheduled_contact.collect_independent_contact_opportunities(
            db, settings=scheduled_contact.get_settings(), now=START,
        )
        assert list(await db.scalars(select(ProactiveOpportunity.id))) == [action]
        row = await db.get_one(ProactiveOpportunity, action)
        assert row.state == "rejected" and row.draft_text is None and row.delivery_operation_id is None
    response = await logged_in.client.get("/v1/life/agenda-controls", params={"date": str(TOMORROW)})
    assert response.status_code == 200 and not response.json()["opportunities"]
    await worker.handle_proactive_dispatch({})
    assert not await _sent()


async def test_concurrent_real_dispatch_keeps_uncertain_operation_and_never_calls_again(logged_in, monkeypatch):
    await _environment(logged_in, monkeypatch, onebot=True)
    proof = await _approve(logged_in)
    action = await _outline(monkeypatch)
    model = _OriginalRouter()
    monkeypatch.setattr(worker, "_MEMORY_ROUTER", model)
    class UncertainConnector(_Connector):
        connector_id = "onebot"
        instance_id = "qa"
        _ling_instance_key = ("onebot", "origtest")
        configured_account_id = "2345"

        def capabilities(self):
            from ling.contracts.v1 import CapabilityDescriptor

            return CapabilityDescriptor(
                capability_id="onebot", version="1", enabled=True, supports_proactive=True,
            )

        async def query_receipt(self, request):
            from ling.contracts.v1 import DeliveryReceipt, DeliveryState

            assert request.operation_id == self.sent[0].operation_id
            return DeliveryReceipt(
                receipt_id="query", operation_id=request.operation_id, channel=self.connector_id,
                state=DeliveryState.uncertain, observed_at=START,
            )

    connector = UncertainConnector(state="uncertain")

    async def connector_for(*_args, **_kwargs):
        return connector

    monkeypatch.setattr(worker, "_group_reply_connector", connector_for)
    _clock(monkeypatch, START)
    await worker.handle_proactive_draft({})
    await asyncio.gather(worker.handle_proactive_dispatch({}), worker.handle_proactive_dispatch({}))
    async with session_scope() as db:
        row = await db.get_one(ProactiveOpportunity, action)
        assert row.state == "uncertain" and row.delivery_state == "uncertain" and row.sent_at is None
        operation = row.delivery_operation_id
        assert operation
    assert len(connector.sent) == 1 and connector.sent[0].operation_id == operation
    assert (await logged_in.client.delete(f"{ROUTE}/{proof}")).status_code == 200
    assert await _approve(logged_in) != proof
    await worker.handle_scheduled_contact({})
    async with session_scope() as db:
        row = await db.get_one(ProactiveOpportunity, action)
        assert row.delivery_operation_id == operation and row.state == "uncertain"
    assert len(connector.sent) == 1


async def test_owner_cookie_original_writes_require_same_origin(logged_in, monkeypatch):
    await _environment(logged_in, monkeypatch)
    denied = await logged_in.client.post(
        ROUTE, json=_body(), headers={"Origin": "https://synthetic-other.invalid"},
    )
    assert denied.status_code == 403
    grant = await _approve(logged_in)
    denied = await logged_in.client.delete(
        f"{ROUTE}/{grant}", headers={"Origin": "https://synthetic-other.invalid"},
    )
    assert denied.status_code == 403
    alive = (await logged_in.client.get(ROUTE)).json()["items"]
    assert {row["id"] for row in alive} == {grant}


async def test_verified_stranger_with_permission_prefers_explicit_window_over_recent_same_person(
    logged_in, monkeypatch,
):
    from ling.infra.models import Subject

    await _environment(logged_in, monkeypatch)
    async with session_scope() as db:
        subject = await db.get_one(Subject, "friend")
        subject.trust_level = "stranger"
        db.add(Window(
            id="competing-b", actor_id=ACTOR, subject_id=subject.id,
            persona_id=logged_in.settings.persona_id, channel="web", visibility="subject_private",
            last_message_at=EVENING - timedelta(minutes=1),
        ))
    await _approve(logged_in)
    async with session_scope() as db:
        await scheduled_contact.collect_independent_contact_opportunities(
            db, settings=scheduled_contact.get_settings(), now=START - timedelta(minutes=1),
        )
        assert not await db.scalar(select(ProactiveOpportunity))
    (candidate,) = await _collect()
    assert candidate.target_window_id == "b" and candidate.not_before == START
    delivery = _OriginalRouter()
    monkeypatch.setattr(worker, "_MEMORY_ROUTER", delivery)
    _clock(monkeypatch, START)
    await worker.handle_scheduled_contact({})
    assert await _sent() == [("b", WORDING)]
    assert delivery.calls[-1][0]["recipient"] == ""
