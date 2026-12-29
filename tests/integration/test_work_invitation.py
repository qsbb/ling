"""Self-directed creation → a voluntary private invitation → an authenticated reading."""

from __future__ import annotations

import asyncio
import json
from dataclasses import replace
from datetime import datetime, timedelta

import pytest
from sqlalchemy import select

from ling import worker
from ling.api.deps import get_settings_dep
from ling.api.routes import saved_results
from ling.domains.consent.service import ConsentService
from ling.infra.db import session_scope
from ling.infra.models import (
    Message,
    OutboxEvent,
    ProactiveOpportunity,
    Window,
    WindowDialogueOverride,
    WorkEvent,
    WorkRow,
)
from ling.kernel import scheduled_contact
from ling.kernel.work.runtime import advance
from ling.models.router import StreamOutcome
from ling.ports.model import ModelChunk
from tests.integration.test_life_creation import (
    FIRST,
    IDEA,
    LAST,
    NOTE,
    _choose,
    _erase,
    _one_work,
)
from tests.integration.test_life_creation import (
    motive_gap as motive_gap,
)
from tests.integration.test_life_creation import (
    private_days as private_days,
)
from tests.integration.test_life_creation import (
    route as route,
)
from tests.integration.test_life_creation import (
    yesterday as yesterday,
)
from tests.integration.test_scheduled_contact import _clock, _rows, _sent, contact_material
from tests.integration.test_work import Model, get, post

pytestmark = pytest.mark.w0_web
EXCERPT = "接了一小片月亮"
INVITE = "我刚写完一篇东西，想听听你对结尾的看法。要不要在取阅作品里读一读？"
READ = "/v1/sessions/here/saved-results"


class Choices:
    def __init__(self, *decisions, before_words=None):
        self.decisions = list(decisions)
        self.before_words = before_words
        self.calls = []
        self.prompts = []

    async def stream(self, config, *, messages, tools=(), **kwargs):
        assert not tools
        self.prompts.append("\n".join(m.content for m in messages))
        material = contact_material(messages)
        if material:
            self.calls.append(material)
            assert material["topic_kind"] == "private_work_invitation"
            text = INVITE
        else:
            context = json.loads(messages[-1].content)
            self.calls.append(context)
            decision = self.decisions.pop(0)
            data = decision if isinstance(decision, dict) else {"decision": "invite" if decision == "draft" else decision}
            if decision == "later":
                data["review_at"] = (datetime.fromisoformat(context["now"]) + timedelta(minutes=10)).isoformat()
            if self.before_words:
                await self.before_words()
            text = json.dumps(data, ensure_ascii=False)
        yield ModelChunk(delta=text), StreamOutcome()
        yield ModelChunk(done=True, finish_reason="stop"), StreamOutcome(text=text)


@pytest.fixture
async def edition(logged_in, route, yesterday, monkeypatch):
    settings = worker.get_settings()
    await _choose(logged_in, route, {"action": "work", "ref": "m1"})
    wid = (await _one_work()).id
    for body in (FIRST, LAST):
        assert await advance(settings, Model(dict(action="write", text=body, note=NOTE)), clock=lambda: route.now)
    ref = (await get(logged_in, wid))["latest"]
    assert await advance(settings, Model(dict(action="submit", ref=ref, note="喜欢现在的结尾")), clock=lambda: route.now)
    for path in ("/v1/life/observations/contact-pause", "/v1/relationship/preferences/pause"):
        result = await logged_in.client.put(path, json={"paused": False})
        assert result.status_code == 200, result.text
    async with session_scope() as db:
        for name in ("here", "elsewhere"):
            db.add(Window(id=name, actor_id=settings.actor_id, subject_id=logged_in.subject_id,
                          visibility="subject_private", persona_id=settings.persona_id, title=name))
        await ConsentService(db).grant(subject_id=logged_in.subject_id, scope="proactive_contact")
    monkeypatch.setattr(scheduled_contact, "get_settings", lambda: settings)
    monkeypatch.setattr(saved_results, "utcnow", lambda: route.now)
    _clock(monkeypatch, route.now)
    state = await get(logged_in, wid)
    assert state["state"] == "completed"
    assert state["private_creation"] and not state["can_deliver"]
    assert "here" in {choice["window_id"] for choice in state["invitation"]["choices"]}, state
    event = await get(logged_in, wid, f"/artifacts/{ref}")
    assert event["body"] == LAST
    return wid, {
        "window_id": "here", "revision": state["revision"], "version": state["version"], "ref": ref,
        "digest": event["digest"], "confirm": "invite_to_this_private_edition", "excerpt": EXCERPT,
        "expires_at": (route.now + timedelta(hours=2)).isoformat(),
    }


async def allow(env, edition, *, key="approve", code=200, **fields):
    wid, payload = edition
    return await post(env, {**payload, **fields}, path=f"/{wid}/invitation", key=key, code=code)


async def listings(env, path=READ):
    r = await env.client.get(path)
    assert r.status_code == 200, r.text
    assert "no-store" in r.headers["cache-control"]
    return r.json()


def link(edition, approval):
    wid, data = edition
    return f"{READ}/{wid}/{data['revision']}/{data['ref']}?grant={approval.get('grant', approval['event'])}"


async def test_one_invitation_only_after_choice_and_real_receipt(logged_in, edition, monkeypatch):
    env = logged_in
    wid, _ = edition
    model = Choices("draft")
    monkeypatch.setattr(worker, "_MEMORY_ROUTER", model)
    assert not await _rows()
    approval = await allow(env, edition)
    assert await allow(env, edition) == approval
    assert not await listings(env)
    path = link(edition, approval)
    assert (await env.client.get(path)).status_code == 404
    async with session_scope() as db:
        [row] = await _rows()
        assert row.state == "candidate" and row.target_window_id == "here" and row.draft_text is None
        assert all(text not in row.reason for text in (IDEA, FIRST, NOTE, LAST, EXCERPT))
        wake = await db.scalar(select(OutboxEvent).where(OutboxEvent.topic == "proactive.scheduled"))
        assert wake and wake.payload == {}
    await worker.handle_proactive_draft({})
    [row] = await _rows()
    assert row.state == "bound_candidate", (row.state, row.last_gate_reasons, row.rejected_reason, model.calls)
    assert not await _sent() and not await listings(env)
    decision, wording = model.calls
    assert EXCERPT in decision["topic"] and EXCERPT in wording["topic"]
    assert all(s not in str(model.prompts) for s in (IDEA, FIRST, LAST, NOTE, "喜欢现在的结尾"))
    assert "recent" not in wording and "expires_at" not in wording
    await asyncio.gather(worker.handle_proactive_dispatch({}), worker.handle_proactive_dispatch({}))
    await worker.handle_scheduled_contact({})
    assert await _sent() == [("here", INVITE)]
    assert not await listings(env, READ.replace("here", "elsewhere"))
    assert (await env.client.get(path.replace("here", "elsewhere"))).status_code == 404
    [item] = await listings(env)
    assert item["id"] == wid and item["title"] == INVITE and item["invitation"] == approval["event"]
    assert item["grant"] == approval["grant"]
    assert item["message_id"] and LAST not in str(item)
    assert (await listings(env, path))["body"] == LAST
    status = (await get(env, wid))["invitation"]["current"]
    assert status["state"] == "available" and status["sent_at"]
    assert status["grant"] == approval["grant"]
    after = await _one_work()
    assert not after.subject_id and not after.window_id and after.delivery["mode"] == "none"
    assert await _sent() == [("here", INVITE)]


async def _revoke(env, edition, approval):
    return await env.client.delete(f"/v1/work/{edition[0]}/invitation/{approval.get('grant', approval['event'])}")


@pytest.mark.parametrize("waiting", ["decision", "wording"])
async def test_withdrawal_in_the_model_queue_stops_the_request_itself(logged_in, edition, monkeypatch, waiting):
    """A delayed model request must not receive an excerpt that has just been withdrawn."""
    grant = await allow(logged_in, edition)
    sent_to_provider = []
    withdrawn = []

    class Queued(Choices):
        async def stream(self, config, *, messages, **kwargs):
            step = "wording" if contact_material(messages) else "decision"
            if step == waiting:
                recheck = kwargs.get("recheck_authorization")
                if recheck:
                    await recheck()
                withdrawn.append((await _revoke(logged_in, edition, grant)).status_code)
                if recheck:
                    await recheck()
            sent_to_provider.append(step)
            async for item in super().stream(config, messages=messages, **kwargs):
                yield item

    monkeypatch.setattr(worker, "_MEMORY_ROUTER", Queued("draft"))
    await worker.handle_scheduled_contact({})
    assert withdrawn == [200]
    assert sent_to_provider == ([] if waiting == "decision" else ["decision"])
    assert not await _sent() and not await listings(logged_in)
    [row] = await _rows()
    assert row.state == "rejected" and not row.draft_text


async def _incoming(env, route, name, text, *, unread=False):
    from ling.domains.conversation.service import ConversationService

    async with session_scope() as db:
        msg = await ConversationService(db, actor_id=env.settings.actor_id).add_message(
            name, role="user", sender_subject_id=env.subject_id, text=text,
        )
        row = await db.get_one(Message, msg.message_id)
        row.created_at = route.now - timedelta(hours=1)
        row.attention_state = "unseen" if unread else "seen"
        row.seen_at = None if unread else row.created_at
        return row.id


async def test_can_pass_or_wait_and_reconsider_using_only_the_recent_seen_topic(
    logged_in, route, edition, monkeypatch,
):
    model = Choices("later", "pass")
    monkeypatch.setattr(worker, "_MEMORY_ROUTER", model)
    await _incoming(logged_in, route, "elsewhere", "另一个窗口的请求")
    await _incoming(logged_in, route, "here", "今天有点累")
    await allow(logged_in, edition, excerpt="")
    await worker.handle_scheduled_contact({})
    [row] = await _rows()
    assert row.state == "candidate" and row.not_before == route.now + timedelta(minutes=10)
    assert row.last_gate_reasons == ["角色选择稍后再考虑联系"]
    assert "我上次对这份邀请的决定" not in model.calls[0]
    assert model.calls[0]["最近对方说"]["原话"] == "今天有点累"
    assert (await get(logged_in, edition[0]))["invitation"]["current"]["state"] == "candidate"
    route.now = row.not_before
    _clock(monkeypatch, route.now)
    await _incoming(logged_in, route, "here", "我先去陪家人啦")
    await worker.handle_scheduled_contact({})
    await worker.handle_scheduled_contact({})
    assert len(model.calls) == 2 and model.calls[1]["后来对方说"]["原话"] == "我先去陪家人啦"
    assert model.calls[1]["上次考虑时听到的原话"] == model.calls[0]["最近对方说"]
    assert model.calls[1]["我上次对这份邀请的决定"] == {
        "当时": model.calls[0]["now"], "想再考虑的时间": model.calls[1]["now"],
    }
    assert model.calls[0]["最近对方说"]["当时"] < model.calls[1]["后来对方说"]["当时"]
    assert all(text not in str(model.prompts) for text in ("另一个窗口的请求", LAST, EXCERPT, IDEA, NOTE))
    assert (await get(logged_in, edition[0]))["invitation"]["current"]["state"] == "passed"
    assert not await _sent() and not await listings(logged_in)
    assert (await _one_work()).state == "completed"


@pytest.mark.parametrize("change", ["withdraw", "inspiration", "consent", "role", "draft"])
async def test_permission_loss_between_deliberation_and_wording_blocks_the_second_call(
    logged_in, route, yesterday, edition, monkeypatch, change,
):
    approval = await allow(logged_in, edition)

    async def interrupt():
        if change == "withdraw":
            assert (await _revoke(logged_in, edition, approval)).status_code == 200
        elif change == "inspiration":
            await _erase(logged_in, route, yesterday)
        else:
            async with session_scope() as db:
                if change == "consent":
                    await ConsentService(db).revoke(subject_id=logged_in.subject_id, scope="proactive_contact")
                    await ConsentService(db).grant(subject_id=logged_in.subject_id, scope="proactive_contact")
                elif change == "role":
                    db.add(WindowDialogueOverride(window_id="here", overrides={"persona_id": "someone_else"}, updated_by="test"))
                else:
                    saved = await db.get_one(WorkEvent, (edition[0], edition[1]["ref"]))
                    saved.data = {**saved.data, "body": LAST + "变更"}

    model = Choices("draft", before_words=interrupt)
    monkeypatch.setattr(worker, "_MEMORY_ROUTER", model)
    await asyncio.wait_for(worker.handle_scheduled_contact({}), 10)
    assert len(model.calls) == 1 and not await _sent()
    [candidate] = await _rows()
    assert candidate.draft_text is None and candidate.delivery_operation_id is None
    assert not await listings(logged_in)
    assert (await logged_in.client.get(link(edition, approval))).status_code == 404


async def test_cancel_drafted_invitation_and_authorize_a_different_private_chat(
    logged_in, edition, monkeypatch,
):
    model = Choices("draft", "draft")
    monkeypatch.setattr(worker, "_MEMORY_ROUTER", model)
    old = await allow(logged_in, edition)
    await worker.handle_proactive_draft({})
    assert (await _rows())[0].draft_text == INVITE
    assert (await _revoke(logged_in, edition, old)).status_code == 200
    assert await allow(logged_in, edition) == old
    assert (await _rows())[0].draft_text is None
    await worker.handle_proactive_dispatch({})
    assert not await _sent()
    state = await get(logged_in, edition[0])
    new = await allow(logged_in, edition, key="new", window_id="elsewhere", version=state["version"])
    assert new != old
    assert (await _revoke(logged_in, edition, old)).status_code == 404
    await worker.handle_scheduled_contact({})
    assert await _sent() == [("elsewhere", INVITE)]
    assert not await listings(logged_in)
    path = link(edition, new).replace("here", "elsewhere")
    assert (await listings(logged_in, path))["body"] == LAST
    assert (await logged_in.client.get(link(edition, old).replace("here", "elsewhere"))).status_code == 404


@pytest.mark.parametrize("loss", ["withdraw", "reader_close", "source", "expired", "recalled", "forget"])
async def test_lost_access_hides_even_the_entry_and_cannot_erase_a_sent_invitation(
    logged_in, edition, yesterday, route, monkeypatch, loss,
):
    model = Choices("draft")
    monkeypatch.setattr(worker, "_MEMORY_ROUTER", model)
    grant = await allow(logged_in, edition)
    await worker.handle_scheduled_contact({})
    path = link(edition, grant)
    [entry] = await listings(logged_in)
    assert (await listings(logged_in, path))["body"] == LAST
    if loss == "withdraw":
        assert (await _revoke(logged_in, edition, grant)).status_code == 200
    elif loss == "reader_close":
        close = path.replace("?grant", "/withdraw?grant")
        assert (await logged_in.client.post(close, json={})).status_code == 200
    elif loss == "source":
        await _erase(logged_in, route, yesterday)
    elif loss == "expired":
        route.now += timedelta(hours=2)
    elif loss == "forget":
        from tests.integration.test_work import command

        await command(logged_in, edition[0], "forget")
    else:
        async with session_scope() as db:
            message = await db.get_one(Message, entry["message_id"])
            message.recalled_at = route.now
    assert not await listings(logged_in)
    assert (await logged_in.client.get(path)).status_code == 404
    assert (await _rows())[0].state == "sent"
    assert await _sent() == [("here", INVITE)]


async def test_exact_permission_and_stale_controls(logged_in, edition, route):
    for overrides in (
        {"ref": edition[1]["ref"] - 1}, {"version": 1}, {"digest": "a" * 64},
        {"excerpt": FIRST}, {"excerpt": " "}, {"expires_at": route.now.isoformat()},
    ):
        await allow(logged_in, edition, code=409, **overrides)
    await allow(logged_in, edition, code=422, confirm="anything")
    await allow(logged_in, edition, code=422, another_user="not-me")
    await allow(logged_in, edition, code=422, expires_at="2031-01-01T00:00:00")
    await allow(logged_in, edition, code=422, excerpt="圆" * 221)
    for field, value in (("visibility", "group_scope"), ("channel", "onebot"), ("archived", True)):
        async with session_scope() as db:
            win = await db.get_one(Window, "here")
            prior = getattr(win, field)
            setattr(win, field, value)
            if field == "channel":
                win.origin_status = "unknown"
        await allow(logged_in, edition, code=409)
        async with session_scope() as db:
            win = await db.get_one(Window, "here")
            setattr(win, field, prior)
            if field == "channel":
                win.origin_status = "not_applicable"
    assert not await _rows()
    results = await asyncio.gather(allow(logged_in, edition), allow(logged_in, edition))
    assert results[0] == results[1] and len(await _rows()) == 1
    await allow(logged_in, edition, code=409, window_id="elsewhere")
    await allow(logged_in, edition, code=409, key="repeat")
    assert len(await _rows()) == 1


async def test_unsent_or_similar_text_never_unlocks_a_private_draft(logged_in, edition, route, monkeypatch):
    model = Choices("draft")
    monkeypatch.setattr(worker, "_MEMORY_ROUTER", model)
    grant = await allow(logged_in, edition)
    await worker.handle_proactive_draft({})
    from ling.domains.conversation.service import ConversationService

    async with session_scope() as db:
        row = (await db.scalars(select(ProactiveOpportunity))).one()
        row.state, row.sent_at, row.rejected_reason = "sent", route.now, "web"
        await ConversationService(db, actor_id=row.actor_id).add_message("here", role="actor", text=INVITE)
    assert not await listings(logged_in)
    assert (await logged_in.client.get(link(edition, grant))).status_code == 404


async def test_no_permission_to_another_person_or_from_a_member_or_another_origin(
    logged_in, edition, monkeypatch,
):
    from tests.integration.test_life_timeline import _create_member, _login, _member_client

    other = await _create_member()
    wid, data = edition
    async with session_scope() as db:
        db.add(Window(id="other", actor_id=logged_in.settings.actor_id, subject_id=other,
                      visibility="subject_private", persona_id=logged_in.settings.persona_id))
        await ConsentService(db).grant(subject_id=other, scope="proactive_contact")
    await allow(logged_in, edition, code=409, window_id="other")
    path = f"/v1/work/{wid}/invitation"
    headers = {"Idempotency-Key": "x", "Origin": "https://unrelated.invalid"}
    assert (await logged_in.client.post(path, json=data, headers=headers)).status_code == 403
    assert not await _rows()
    grant = await allow(logged_in, edition)
    url = path + "/" + grant["grant"]
    assert (await logged_in.client.delete(url, headers=headers)).status_code == 403
    monkeypatch.setattr(worker, "_MEMORY_ROUTER", Choices("draft"))
    await worker.handle_scheduled_contact({})
    assert (await listings(logged_in, link(edition, grant)))["body"] == LAST
    async with _member_client(logged_in) as guest:
        await _login(guest)
        assert (await guest.post(path, json=data, headers={"Idempotency-Key": "x"})).status_code == 403
        assert (await guest.delete(url)).status_code == 403
        assert (await guest.get(READ)).status_code == 404
        assert (await guest.get(link(edition, grant))).status_code == 404
        assert (await guest.get(READ.replace("here", "other"))).json() == []
        assert (await guest.get(link(edition, grant).replace("here", "other"))).status_code == 404


async def test_unread_arrival_drops_the_draft_then_reconsiders_the_latest_seen_context(
    logged_in, edition, route, monkeypatch,
):
    await allow(logged_in, edition)
    await _incoming(logged_in, route, "here", "周末想聊你的故事")
    model = Choices("draft", "pass")
    monkeypatch.setattr(worker, "_MEMORY_ROUTER", model)
    await worker.handle_proactive_draft({})
    assert model.calls[0]["最近对方说"]["原话"] == "周末想聊你的故事"
    assert "周末想聊你的故事" not in model.prompts[-1]
    msg = await _incoming(logged_in, route, "here", "家里临时有事改天聊", unread=True)
    await worker.handle_proactive_dispatch({})
    assert not await _sent()
    assert (await _rows())[0].draft_text is None
    await worker.handle_scheduled_contact({})
    assert len(model.calls) == 2 and "家里临时有事改天聊" not in str(model.prompts)
    async with session_scope() as db:
        seen = await db.get_one(Message, msg)
        seen.attention_state, seen.seen_at = "seen", route.now
    route.now += timedelta(minutes=2)
    _clock(monkeypatch, route.now)
    await worker.handle_scheduled_contact({})
    assert len(model.calls) == 3
    assert model.calls[-1]["最近对方说"]["原话"] == "家里临时有事改天聊"
    assert not await _sent()


@pytest.mark.parametrize("block", ["quiet", "limit", "paused", "permission", "changed_source", "expired"])
async def test_dispatch_rechecks_controls_after_an_invitation_is_ready(
    logged_in, edition, yesterday, route, monkeypatch, block,
):
    from tests.integration.test_proactive_dispatch_policy import _publish_dialogue

    await allow(logged_in, edition)
    model = Choices("draft", "pass")
    monkeypatch.setattr(worker, "_MEMORY_ROUTER", model)
    await worker.handle_proactive_draft({})
    assert (await _rows())[0].draft_text == INVITE
    if block == "quiet":
        await _publish_dialogue(logged_in, {"quiet_start_minute": 0, "quiet_end_minute": 1439})
    elif block == "limit":
        await _publish_dialogue(logged_in, {"proactive_daily_limit": 0})
    elif block == "paused":
        result = await logged_in.client.put("/v1/relationship/preferences/pause", json={"paused": True})
        assert result.json()["paused"]
    elif block == "permission":
        async with session_scope() as db:
            await ConsentService(db).revoke(subject_id=logged_in.subject_id, scope="proactive_contact")
    elif block == "changed_source":
        await _erase(logged_in, route, yesterday)
    else:
        route.now += timedelta(hours=2)
        _clock(monkeypatch, route.now)
    await worker.handle_proactive_dispatch({})
    assert not await _sent() and not await listings(logged_in)
    if block in {"quiet", "limit", "paused"}:
        assert (await _rows())[0].draft_text is None
        if block == "paused":
            await logged_in.client.put("/v1/relationship/preferences/pause", json={"paused": False})
        else:
            await _publish_dialogue(logged_in, {"quiet_start_minute": 0, "quiet_end_minute": 0, "proactive_daily_limit": 2})
        route.now += timedelta(minutes=2)
        _clock(monkeypatch, route.now)
        await worker.handle_scheduled_contact({})
        assert len(model.calls) == 3 and not await _sent()


async def test_verify_again_after_receipt_and_do_not_treat_an_unknown_operation_as_delivered(
    logged_in, edition, monkeypatch, route,
):
    approval = await allow(logged_in, edition)
    model = Choices("draft")
    monkeypatch.setattr(worker, "_MEMORY_ROUTER", model)
    await worker.handle_proactive_draft({})
    async with session_scope() as db:
        row = (await db.scalars(select(ProactiveOpportunity))).one()
        row.state = row.delivery_state = "uncertain"
        row.delivery_operation_id = "op_unresolved"
        row.sent_at = None
    await worker.handle_scheduled_contact({})
    assert not await _sent() and not await listings(logged_in)
    assert (await get(logged_in, edition[0]))["invitation"]["current"]["state"] == "uncertain"
    assert (await _revoke(logged_in, edition, approval)).status_code == 200
    [after] = await _rows()
    assert after.state == "uncertain" and after.delivery_operation_id == "op_unresolved"
    assert (await _one_work()).state == "completed"
    state = await get(logged_in, edition[0])
    await allow(logged_in, edition, key="try-again", version=state["version"], code=409)
    assert "待核实" in state["invitation"]["unavailable"]
    assert len(await _rows()) == 1
    # The original operation is later confirmed not sent. This does not itself reissue anything.
    async with session_scope() as db:
        original = await db.get_one(ProactiveOpportunity, after.id)
        original.state = original.delivery_state = "failed"
    await worker.handle_scheduled_contact({})
    assert not await _sent()
    assert (await get(logged_in, edition[0]))["invitation"]["choices"]
    await allow(logged_in, edition, key="approved-again", version=state["version"])
    assert len(await _rows()) == 2


async def test_replacing_the_inspiration_revision_also_blocks_the_same_verified_draft(
    logged_in, edition, monkeypatch,
):
    grant = await allow(logged_in, edition)
    model = Choices("draft")
    monkeypatch.setattr(worker, "_MEMORY_ROUTER", model)
    await worker.handle_scheduled_contact({})
    assert (await listings(logged_in, link(edition, grant)))["body"] == LAST
    async with session_scope() as db:
        work = await db.get_one(WorkRow, edition[0])
        initial = work.source["inspiration"]
        work.source = {**work.source, "inspiration": {**initial, "revision": initial["revision"] + 1}}
    assert (await logged_in.client.get(link(edition, grant))).status_code == 404
    assert not await listings(logged_in)


@pytest.fixture
async def author(logged_in):
    from tests.integration.test_persona_profiles import _activate, _draft, _publish, _save

    client = logged_in.client
    base = await client.post("/v1/personas", json={
        "display_name": "阿絮", "system_prompt": "我喜欢在改稿之前，听一个朋友聊聊她眼里的故事。",
    })
    path, draft = await _draft(client, persona_id=base.json()["persona_id"])
    draft = await _save(client, path, draft, [
        {"id": "private", "text": "熟人有心事时，我愿意晚些再说。", "audience": "private", "purposes": ["proactive"]},
        {"id": "expression", "text": "常用一个轻轻的问句收尾。", "section": "expression"},
        {"id": "owner", "text": "只有作者看得见的设计素材。", "audience": "owner"},
    ])
    await _activate(client, await _publish(client, path, draft))


async def test_the_authors_persona_shapes_the_decision_separately_from_wording(author, logged_in, edition, monkeypatch):
    model = Choices("draft")
    monkeypatch.setattr(worker, "_MEMORY_ROUTER", model)
    await allow(logged_in, edition)
    await worker.handle_scheduled_contact({})
    assert await _sent() == [("here", INVITE)]
    thought, words = model.prompts
    assert "听一个朋友聊聊她眼里的故事" in thought and "熟人有心事时" in thought
    assert "轻轻的问句" not in thought and "轻轻的问句" in words
    assert "设计素材" not in thought + words
    assert all(s not in words for s in ("听一个朋友聊聊她眼里的故事", IDEA, NOTE, LAST))


@pytest.mark.parametrize("decision", [
    {"decision": "invite", "recipient": "elsewhere"},
    {"decision": "invite", "draft": "这段话不能直接发出去"},
    {"decision": "later", "review_at": "2030-05-06T06:00:00"},
    {"decision": "later", "review_at": "2030-05-06T07:00:00Z"},
    {"decision": "later", "review_at": "2030-05-06T05:00:00Z"},
    {"decision": "later", "review_at": None},
    {"decision": "draft", "ref": "c1", "based_on": [], "reason": "a different contract"},
])
async def test_incomplete_or_ambiguous_decision_has_no_side_effects(logged_in, edition, route, monkeypatch, decision):
    model = Choices(decision, "pass")
    monkeypatch.setattr(worker, "_MEMORY_ROUTER", model)
    await allow(logged_in, edition)
    await worker.handle_scheduled_contact({})
    await worker.handle_scheduled_contact({})
    assert len(model.calls) == 1 and not await _sent()
    assert not await listings(logged_in)
    # Only a tool-free choice ran. This is neither a decline nor an invitation
    # with an uncertain delivery. Do not treat a retry as her own "later".
    [row] = await _rows()
    assert row.state == "candidate" and row.draft_text is None
    assert route.now < row.not_before < row.expires_at
    assert (await get(logged_in, edition[0]))["invitation"]["current"]["state"] == "candidate"
    route.now = row.not_before
    _clock(monkeypatch, route.now)
    await worker.handle_scheduled_contact({})
    await worker.handle_scheduled_contact({})
    assert len(model.calls) == 2 and "我上次对这份邀请的决定" not in model.calls[1]
    assert not await _sent() and not await listings(logged_in)
    assert (await get(logged_in, edition[0]))["invitation"]["current"]["state"] == "passed"


async def test_withdrawal_before_reconsidering_an_incomplete_invitation(logged_in, edition, route, monkeypatch):
    model = Choices({"decision": "invite", "recipient": "elsewhere"}, "draft")
    monkeypatch.setattr(worker, "_MEMORY_ROUTER", model)
    grant = await allow(logged_in, edition)
    await worker.handle_scheduled_contact({})
    [row] = await _rows()
    assert (await _revoke(logged_in, edition, grant)).status_code == 200
    route.now = row.not_before
    _clock(monkeypatch, route.now)
    await worker.handle_scheduled_contact({})
    assert len(model.calls) == 1 and not await _sent() and not await listings(logged_in)


@pytest.mark.parametrize("gate", ["off", "zero_limit", "paused"])
async def test_disabled_controls_also_apply_to_direct_approvals(logged_in, edition, gate):
    from tests.integration.test_proactive_dispatch_policy import _publish_dialogue

    if gate == "paused":
        await logged_in.client.put("/v1/life/observations/contact-pause", json={"paused": True})
    else:
        option = {"proactive_delivery_enabled": False} if gate == "off" else {"proactive_daily_limit": 0}
        await _publish_dialogue(logged_in, option)
    assert (await get(logged_in, edition[0]))["invitation"]["unavailable"]
    await allow(logged_in, edition, code=409)
    assert not await _rows()


async def test_observation_off_explains_the_pause_without_hiding_the_work(logged_in, edition, monkeypatch):
    disabled = replace(worker.get_settings(), agenda_observation_enabled=False)
    monkeypatch.setitem(logged_in.app.dependency_overrides, get_settings_dep, lambda: disabled)
    why = "日程观察尚未启用"
    assert (await get(logged_in, edition[0]))["invitation"] == {"unavailable": why}
    assert (await allow(logged_in, edition, code=409))["error"]["message"] == why
    assert not await _rows()
    # Disabling the whole source still hides the private creation itself.
    disabled = replace(disabled, autonomous_life_enabled=False)
    await get(logged_in, edition[0], code=404)
    await allow(logged_in, edition, code=404)


@pytest.mark.parametrize("withdraw", [False, True])
async def test_observation_off_holds_a_pending_invitation_until_rechecked(logged_in, edition, monkeypatch, withdraw):
    model = Choices("draft", "draft")
    monkeypatch.setattr(worker, "_MEMORY_ROUTER", model)
    grant = await allow(logged_in, edition)
    await worker.handle_proactive_draft({})
    assert len(model.calls) == 2
    disabled = replace(worker.get_settings(), agenda_observation_enabled=False)
    with monkeypatch.context() as pause:
        pause.setattr(worker, "get_settings", lambda: disabled)
        pause.setattr(scheduled_contact, "get_settings", lambda: disabled)
        pause.setitem(logged_in.app.dependency_overrides, get_settings_dep, lambda: disabled)
        assert (await get(logged_in, edition[0]))["invitation"]["current"]["state"] == "observation_paused"
        await worker.handle_scheduled_contact({})
        assert len(model.calls) == 2 and not await _sent() and not await listings(logged_in)
        assert (await get(logged_in, edition[0]))["invitation"]["current"]["state"] == "observation_paused"
        if withdraw:
            assert (await _revoke(logged_in, edition, grant)).status_code == 200
    await worker.handle_scheduled_contact({})
    if withdraw:
        assert len(model.calls) == 2 and not await _sent() and not await listings(logged_in)
    else:
        assert len(model.calls) == 4 and await _sent() == [("here", INVITE)]
        # The switch governs contact, not reading a previously delivered invitation.
        monkeypatch.setitem(logged_in.app.dependency_overrides, get_settings_dep, lambda: disabled)
        assert (await get(logged_in, edition[0]))["invitation"]["current"]["state"] == "available"
        assert (await listings(logged_in, link(edition, grant)))["body"] == LAST


async def test_withdrawal_while_dispatch_claim_is_busy_settles_it_without_leaving_a_quota_reservation(
    logged_in, edition, monkeypatch,
):
    from ling.infra.proactive_quota import ProactiveQuotaReservation
    from ling.kernel.proactive import dispatch

    before_check = dispatch._reserve_daily_quota
    grant = await allow(logged_in, edition)
    monkeypatch.setattr(worker, "_MEMORY_ROUTER", Choices("draft"))
    await worker.handle_proactive_draft({})
    calls = []

    async def withdraw_after_claim(*args, **kwargs):
        assert await before_check(*args, **kwargs)
        calls.append(kwargs["opportunity_id"])
        assert (await _revoke(logged_in, edition, grant)).status_code == 200
        state = await get(logged_in, edition[0])
        assert "待核实" in state["invitation"]["unavailable"]
        return True

    monkeypatch.setattr(dispatch, "_reserve_daily_quota", withdraw_after_claim)
    await asyncio.wait_for(worker.handle_proactive_dispatch({}), 10)
    [row] = await _rows()
    assert calls == [row.id] and not await _sent()
    assert row.state == "rejected" and not row.draft_text
    async with session_scope() as db:
        quota = await db.get(ProactiveQuotaReservation, row.id)
        assert not quota or quota.state not in {"reserved", "uncertain", "sent"}
    assert (await get(logged_in, edition[0]))["invitation"]["choices"]


async def test_agenda_may_cancel_but_never_extend_a_deferred_invitation(
    logged_in, route, edition, monkeypatch,
):
    from ling.api.routes import life_timeline

    class Clock(datetime):
        @classmethod
        def now(cls, tz=None):
            return route.now.astimezone(tz)

    monkeypatch.setattr(life_timeline, "datetime", Clock)
    await allow(logged_in, edition)
    model = Choices("later")
    monkeypatch.setattr(worker, "_MEMORY_ROUTER", model)
    await worker.handle_scheduled_contact({})
    url = "/v1/life/agenda-controls"
    result = await logged_in.client.get(url, params={"date": route.now.date().isoformat()})
    assert result.status_code == 200, result.text
    [slot] = result.json()["opportunities"]
    assert slot["fixed_window"] and slot["editable"] and slot["source"] == "作品邀请"
    assert all(secret not in result.text for secret in (NOTE, IDEA, LAST, EXCERPT, edition[0]))
    endpoint = f"{url}/opportunities/{slot['id']}"
    prev = {"previous_start": slot["start"], "previous_end": slot["end"]}
    moved = await logged_in.client.patch(endpoint, json={
        **prev, "operation": "move", "start": slot["start"], "end": (route.now + timedelta(days=1)).isoformat(),
    })
    assert moved.status_code == 409, moved.text
    assert (await logged_in.client.patch(endpoint, json={**prev, "operation": "cancel"})).status_code == 200
    route.now += timedelta(minutes=10)
    _clock(monkeypatch, route.now)
    await worker.handle_scheduled_contact({})
    assert not await _sent() and len(model.calls) == 1
    assert (await get(logged_in, edition[0]))["invitation"]["current"]["state"] == "rejected"


async def test_authorization_choices_filter_out_explicit_session_changes(logged_in, edition):
    async with session_scope() as db:
        db.add(WindowDialogueOverride(window_id="elsewhere", overrides={"persona_id": None}, updated_by="test"))
    choices = (await get(logged_in, edition[0]))["invitation"]["choices"]
    assert "here" in {option["window_id"] for option in choices}
    assert "elsewhere" not in {option["window_id"] for option in choices}
    await allow(logged_in, edition, window_id="elsewhere", code=409)
    assert not await _rows()
    await allow(logged_in, edition, window_id="here")
    assert len(await _rows()) == 1


async def test_only_the_exact_invitation_can_be_read_or_closed(logged_in, edition, monkeypatch):
    grant = await allow(logged_in, edition)
    monkeypatch.setattr(worker, "_MEMORY_ROUTER", Choices("draft"))
    await worker.handle_scheduled_contact({})
    [item] = await listings(logged_in, READ + "?invitations_only=true")
    target = link(edition, grant)
    for url in (
        target.split("?")[0],
        link(edition, {"event": grant["event"] + 1}),
        link((edition[0], {**edition[1], "revision": item["revision"] + 1}), grant),
        link((edition[0], {**edition[1], "ref": item["ref"] - 1}), grant),
    ):
        assert (await logged_in.client.get(url)).status_code == 404
        base, sep, query = url.partition("?")
        assert (await logged_in.client.post(base + "/withdraw" + sep + query, json={})).status_code == 404
    assert (await listings(logged_in, target))["body"] == LAST


@pytest.mark.parametrize("loss", ["status", "consent", "isolation"])
async def test_reading_stops_if_the_receipt_or_authority_changes(logged_in, edition, monkeypatch, loss):
    grant = await allow(logged_in, edition)
    monkeypatch.setattr(worker, "_MEMORY_ROUTER", Choices("draft"))
    await worker.handle_scheduled_contact({})
    [item] = await listings(logged_in)
    target = link(edition, grant)
    async with session_scope() as db:
        if loss == "status":
            message = await db.get_one(Message, item["message_id"])
            message.delivery_confirmed_at = None
        elif loss == "isolation":
            from ling.domains.awareness.service import AwarenessService, IsolationMode

            await AwarenessService(db).set_mode(logged_in.subject_id, IsolationMode.sealed)
            await AwarenessService(db).set_mode(logged_in.subject_id, IsolationMode.per_window)
        else:
            await ConsentService(db).revoke(subject_id=logged_in.subject_id, scope="proactive_contact")
            await ConsentService(db).grant(subject_id=logged_in.subject_id, scope="proactive_contact")
    assert not await listings(logged_in)
    assert (await logged_in.client.get(target)).status_code == 404


@pytest.mark.parametrize("attached", [True, False])
async def test_timing_uses_the_last_plain_message_without_replacing_it_with_an_older_one(
    logged_in, edition, monkeypatch, route, attached,
):
    old = "旧话题，现在有时间。"
    text = "这里有些琐事。" * 40 + "今天先别给我发作品。"
    await _incoming(logged_in, route, "here", old)
    latest = await _incoming(logged_in, route, "here", text)
    if attached:
        async with session_scope() as db:
            message = await db.get_one(Message, latest)
            message.attachments_json = [{"name": "some-private-material"}]
    model = Choices("pass")
    monkeypatch.setattr(worker, "_MEMORY_ROUTER", model)
    await allow(logged_in, edition)
    await worker.handle_scheduled_contact({})
    assert model.calls[0].get("最近对方说", {}).get("原话") == (None if attached else text)
    assert old not in str(model.prompts) and "some-private-material" not in str(model.prompts)
