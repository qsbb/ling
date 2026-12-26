"""Reading, bookmarking and actually responding to a private invitation."""

import asyncio
from datetime import timedelta

import pytest

from ling import worker
from ling.contracts.v1 import Origin
from ling.domains.conversation.service import ConversationService
from ling.infra.db import session_scope
from ling.infra.models import Message, ProactiveDraftBinding
from ling.kernel.autonomy import CHOICE_PROMPT
from ling.models.router import StreamOutcome
from ling.ports.model import ModelChunk
from tests.integration.test_life_creation import _one_work
from tests.integration.test_scheduled_contact import _rows, _sent
from tests.integration.test_work import get
from tests.integration.test_work_invitation import (
    EXCERPT,
    INVITE,
    LAST,
    Choices,
    _revoke,
    allow,
    link,
    listings,
)
from tests.integration.test_work_invitation import edition as edition
from tests.integration.test_work_invitation import motive_gap as motive_gap
from tests.integration.test_work_invitation import private_days as private_days
from tests.integration.test_work_invitation import route as route
from tests.integration.test_work_invitation import yesterday as yesterday
from tests.integration.test_work_invitation_feedback import _web

pytestmark = pytest.mark.w0_web


def endpoint(url):
    return url.replace("?grant=", "/bookmark?grant=")


async def mark(env, url, position, previous=None, status=200):
    result = await env.client.put(endpoint(url), json={"bookmark": position, "expected": previous})
    assert result.status_code == status, result.text
    if status == 200:
        assert result.json() == {"bookmark": position}
        assert "no-store" in result.headers["cache-control"]


async def test_a_short_reply_to_an_invitation_has_context_before_deciding_to_speak(
    logged_in, edition, route, monkeypatch,
):
    approval = await allow(logged_in, edition)
    monkeypatch.setattr(worker, "_MEMORY_ROUTER", Choices("draft"))
    await worker.handle_scheduled_contact({})
    [item] = await listings(logged_in)
    [sent] = await _rows()
    invitation = item["message_id"]
    async with session_scope() as db:
        copy = await ConversationService(db, actor_id=logged_in.settings.actor_id).add_message(
            "here", role="actor", origin=Origin.simulated, text=INVITE,
        )
        (await db.get_one(Message, copy.message_id)).delivery_confirmed_at = route.now

    prompts = []
    dialogue = []
    defer_choice = False
    router = logged_in.app.state.router
    original = router.stream

    async def capture(config, *, profile, messages, **kwargs):
        if profile == "life.action" and CHOICE_PROMPT in messages[0].content:
            prompts.append(messages[-1].content)
            answer = "?" if defer_choice else '{"respond":true,"reason":"想接着聊。"}'
            yield ModelChunk(delta=answer), StreamOutcome()
            yield ModelChunk(done=True, finish_reason="stop"), StreamOutcome()
            return
        if profile.startswith("dialogue."):
            dialogue.extend(m.content for m in messages if isinstance(m.content, str))
        async for part in original(config, profile=profile, messages=messages, **kwargs):
            yield part

    monkeypatch.setattr(router, "stream", capture)

    async def respond(key, quote, *, known):
        prompts.clear()
        dialogue.clear()
        await _web(logged_in, route, "好呀，谢谢。", key=key, quote=quote)
        [question] = prompts
        assert "好呀，谢谢。" in question
        assert ("作品邀请" in question) is known
        assert ("作者" in question) is known
        assert all(secret not in question for secret in (INVITE, LAST, EXCERPT, invitation, edition[0]))
        spoken_to = "\n".join(dialogue)
        assert "好呀，谢谢。" in spoken_to
        assert ("作品邀请" in spoken_to) is known
        if known:
            assert INVITE in spoken_to and "作者" in spoken_to
            assert all(secret not in spoken_to for secret in (LAST, EXCERPT, invitation, edition[0]))

    await respond("same-words", copy.message_id, known=False)
    await respond("unrelated", None, known=False)
    await respond("direct-quote", invitation, known=True)
    # When the separate chooser fails, dialogue can still decide and speak.
    defer_choice = True
    await respond("combined", invitation, known=True)
    defer_choice = False
    assert (await _revoke(logged_in, edition, approval)).status_code == 200
    # Closing the manuscript does not retract the already delivered invitation.
    await respond("history", invitation, known=True)
    assert not await listings(logged_in)
    async with session_scope() as db:
        binding = await db.get_one(ProactiveDraftBinding, sent.id)
        snapshot = dict(binding.snapshot)
        binding.snapshot = {**snapshot, "persona_id": "another"}
    await respond("other-author", invitation, known=False)
    async with session_scope() as db:
        (await db.get_one(ProactiveDraftBinding, sent.id)).snapshot = snapshot
        (await db.get_one(Message, invitation)).delivery_confirmed_at = None
    await respond("unconfirmed", invitation, known=False)
    async with session_scope() as db:
        msg = await db.get_one(Message, invitation)
        msg.delivery_confirmed_at = msg.memory_hidden_at = route.now
    await respond("hidden", invitation, known=False)


async def test_bookmark_does_not_change_the_work_conversation_or_next_invitation(logged_in, edition, monkeypatch):
    wid, data = edition
    approval = await allow(logged_in, edition)
    url = link(edition, approval)
    await mark(logged_in, url, [1, 3], status=404)
    model = Choices("draft")
    monkeypatch.setattr(worker, "_MEMORY_ROUTER", model)
    await worker.handle_scheduled_contact({})
    assert "bookmark" not in await listings(logged_in, url)
    prior = await _one_work()
    index = await listings(logged_in)
    detail = await get(logged_in, wid)
    quote = [LAST.index("缺口"), LAST.index("窗外") + 2]
    await mark(logged_in, url, quote)
    await mark(logged_in, url, quote)  # a lost response can be retried
    assert await listings(logged_in, url) == {"body": LAST, "ref": data["ref"], "bookmark": quote}
    assert await listings(logged_in) == index
    assert await get(logged_in, wid) == detail
    updated = await _one_work()
    assert (prior.cursor, prior.updated_at, prior.fingerprint) == (updated.cursor, updated.updated_at, updated.fingerprint)
    assert prior.progress == updated.progress and prior.delivery == updated.delivery
    assert "缺口转向窗外" not in str(updated.source)
    await worker.handle_scheduled_contact({})
    assert len(model.calls) == 2 and len(await _sent()) == 1
    await mark(logged_in, url, None, quote)
    assert "bookmark" not in await listings(logged_in, url)
    assert (await _one_work()).source == prior.source
    await mark(logged_in, url, quote)
    assert (await _revoke(logged_in, edition, approval)).status_code == 200
    await mark(logged_in, url, [2, 4], quote, status=404)
    assert "bookmark" not in str((await _one_work()).source)
    fresh = await allow(logged_in, edition, key="again", version=(await get(logged_in, wid))["version"])
    await mark(logged_in, url, [2, 4], status=404)
    assert fresh["event"] != approval["event"]


@pytest.mark.parametrize("stage", ["allowed", "drafted", "sent"])
async def test_restore_keeps_the_manuscript_but_never_reopens_an_invitation(logged_in, edition, monkeypatch, stage):
    from ling.kernel.work.restore import quarantine

    wid, data = edition
    old = await allow(logged_in, edition)
    url = link(edition, old)
    model = Choices("draft", "draft")
    monkeypatch.setattr(worker, "_MEMORY_ROUTER", model)
    if stage == "drafted":
        await worker.handle_proactive_draft({})
        assert (await _rows())[0].draft_text == INVITE
    elif stage == "sent":
        await worker.handle_scheduled_contact({})
        await mark(logged_in, url, [1, 3])
        assert (await listings(logged_in, url))["bookmark"] == [1, 3]

    messages, calls = await _sent(), len(model.calls)
    markers = {wid: {"actor": worker.get_settings().actor_id, "state": "completed", "revision": data["revision"]}}
    async with session_scope() as db:
        await quarantine(db, markers if stage == "sent" else {})
    await worker.handle_scheduled_contact({})
    assert await _sent() == messages and len(model.calls) == calls
    assert not await listings(logged_in)
    assert (await logged_in.client.get(url)).status_code == 404
    await mark(logged_in, url, [2, 4], status=404)
    assert "bookmark" not in (await _one_work()).source
    [row] = await _rows()
    if stage != "sent":
        assert row.state == "rejected" and not row.draft_text
        async with session_scope() as db:
            assert await db.get(ProactiveDraftBinding, row.id) is None

    assert (await get(logged_in, wid, f"/artifacts/{data['ref']}"))["body"] == LAST
    detail = await get(logged_in, wid)
    assert detail["state"] == "completed" and detail["invitation"]["choices"]
    fresh = await allow(logged_in, edition, key="after-restore", version=detail["version"])
    assert fresh["event"] != old["event"]
    await worker.handle_scheduled_contact({})
    assert (await logged_in.client.get(url)).status_code == 404
    assert await listings(logged_in, link(edition, fresh)) == {"body": LAST, "ref": data["ref"]}


@pytest.mark.parametrize("stage", ["failed_restore", "forgotten", "uncertain"])
async def test_restore_respects_later_evidence_and_is_atomic(logged_in, edition, monkeypatch, stage):
    from ling.infra.models import ProactiveOpportunity
    from ling.kernel.work.restore import quarantine

    wid, data = edition
    grant = await allow(logged_in, edition)
    model = Choices("draft")
    monkeypatch.setattr(worker, "_MEMORY_ROUTER", model)
    await worker.handle_proactive_draft({})
    [before] = await _rows()
    marker = {"actor": worker.get_settings().actor_id}
    if stage == "failed_restore":
        with pytest.raises(KeyError):
            async with session_scope() as db:
                await quarantine(db, {wid: {**marker, "state": "completed"}})
        await worker.handle_scheduled_contact({})
        assert (await listings(logged_in, link(edition, grant)))["body"] == LAST
        return
    if stage == "uncertain":
        async with session_scope() as db:
            row = await db.get_one(ProactiveOpportunity, before.id)
            row.state = row.delivery_state = "uncertain"
            row.delivery_operation_id = "unresolved"

    async with session_scope() as db:
        state = "forgotten" if stage == "forgotten" else "completed"
        await quarantine(db, {wid: {**marker, "revision": data["revision"], "state": state}})
        await quarantine(db, {})
    await worker.handle_scheduled_contact({})
    assert not await _sent() and not await listings(logged_in) and len(model.calls) == 2
    [after] = await _rows()
    if stage == "forgotten":
        await get(logged_in, wid, code=404)
        assert after.state == "rejected" and not after.draft_text
        assert not (await _one_work()).source
    else:
        assert after.state == "uncertain" and after.delivery_operation_id == "unresolved"
        detail = await get(logged_in, wid)
        assert "待核实" in detail["invitation"]["unavailable"]
        await allow(logged_in, edition, key="check", version=detail["version"], code=409)


async def test_another_grant_at_the_same_event_cannot_read_move_or_withdraw(logged_in, edition, monkeypatch):
    """Two copies of one backup can issue the same next work event with distinct permissions."""
    from ling.api.deps import get_session
    from ling.kernel.work.restore import quarantine

    async def approve_copy(db):
        await quarantine(db, {})
        version = (await get(logged_in, edition[0]))["version"]
        return version, await allow(logged_in, edition, version=version)

    # Rewind the database once, keeping the handle returned to the first browser.
    async with session_scope() as db:
        async def fork():
            yield db

        with monkeypatch.context() as branch:
            branch.setitem(logged_in.app.dependency_overrides, get_session, fork)
            _, previous = await approve_copy(db)
            await db.rollback()
            version, active = await approve_copy(db)
    assert previous["event"] == active["event"] and previous["grant"] != active["grant"]
    monkeypatch.setattr(worker, "_MEMORY_ROUTER", Choices("draft"))
    await worker.handle_scheduled_contact({})
    url = link(edition, active)
    await mark(logged_in, url, [2, 5])
    for stale in ({"event": active["event"]}, previous):
        stale_url = link(edition, stale)
        assert (await logged_in.client.get(stale_url)).status_code == 404
        await mark(logged_in, stale_url, [1, 2], [2, 5], status=404)
        close = stale_url.replace("?grant=", "/withdraw?grant=")
        assert (await logged_in.client.post(close, json={})).status_code == 404
        assert (await _revoke(logged_in, edition, stale)).status_code == 404
    assert (await listings(logged_in, url))["bookmark"] == [2, 5]
    assert (await _revoke(logged_in, edition, active)).status_code == 200
    assert await allow(logged_in, edition, version=version) == active
    assert not await listings(logged_in)


async def test_legacy_grant_remains_readable_without_admitting_numeric_links_for_new_ones(logged_in, edition, monkeypatch):
    from ling.infra.models import WorkEvent

    wid = edition[0]
    active = await allow(logged_in, edition)
    monkeypatch.setattr(worker, "_MEMORY_ROUTER", Choices("draft", "draft"))
    await worker.handle_scheduled_contact({})
    async with session_scope() as db:
        event = await db.get_one(WorkEvent, (wid, active["event"]))
        event.data = {k: v for k, v in event.data.items() if k != "opportunity"}

    old = {"event": active["event"]}
    legacy_url = link(edition, old)
    await mark(logged_in, legacy_url, [1, 4])
    [item] = await listings(logged_in)
    assert item["grant"] == active["grant"]
    assert (await listings(logged_in, link(edition, active)))["bookmark"] == [1, 4]
    assert (await _revoke(logged_in, edition, old)).status_code == 200
    detail = await get(logged_in, wid)
    fresh = await allow(logged_in, edition, key="new", version=detail["version"])
    await worker.handle_scheduled_contact({})
    assert (await logged_in.client.get(legacy_url)).status_code == 404
    assert (await logged_in.client.get(link(edition, {"event": fresh["event"]}))).status_code == 404
    assert "bookmark" not in await listings(logged_in, link(edition, fresh))


async def test_two_open_readers_cannot_silently_overwrite_or_remove_a_newer_place(logged_in, edition, monkeypatch):
    url = link(edition, await allow(logged_in, edition))
    monkeypatch.setattr(worker, "_MEMORY_ROUTER", Choices("draft"))
    await worker.handle_scheduled_contact({})
    places = [[0, 3], [3, len(LAST)]]
    replies = await asyncio.gather(*(
        logged_in.client.put(endpoint(url), json={"bookmark": place, "expected": None}) for place in places
    ))
    assert sorted(r.status_code for r in replies) == [200, 409]
    [winner] = [r.json()["bookmark"] for r in replies if r.status_code == 200]
    assert (await listings(logged_in, url))["bookmark"] == winner
    other = next(place for place in places if place != winner)
    await mark(logged_in, url, other, winner)
    await mark(logged_in, url, None, winner, status=409)
    assert (await listings(logged_in, url))["bookmark"] == other
    await mark(logged_in, url, None, other)
    assert "bookmark" not in await listings(logged_in, url)


async def test_only_this_reader_can_mark_the_still_delivered_edition(logged_in, edition, monkeypatch):
    from tests.integration.test_life_timeline import _create_member, _login, _member_client

    await _create_member()
    approval = await allow(logged_in, edition)
    url = link(edition, approval)
    monkeypatch.setattr(worker, "_MEMORY_ROUTER", Choices("draft"))
    await worker.handle_scheduled_contact({})
    position = [0, 2]
    data = {"bookmark": position, "expected": None}
    async with _member_client(logged_in) as guest:
        await _login(guest)
        assert (await guest.put(endpoint(url), json=data)).status_code == 403
    assert (await logged_in.client.put(
        endpoint(url), json=data, headers={"Origin": "https://unrelated.invalid"},
    )).status_code == 403
    await mark(logged_in, url.replace("/here/", "/elsewhere/"), position, status=404)
    await mark(logged_in, link(edition, {"event": approval["event"] + 1}), position, status=404)
    for bad in ([-1, 0], [0, 0], [2, 1], [0, len(LAST) + 1], [True, 2], ["0", 2], [0], [0, 2, 4]):
        await mark(logged_in, url, bad, status=422)
    assert (await logged_in.client.put(endpoint(url), json={**data, "text": LAST})).status_code == 422
    assert (await logged_in.client.put(endpoint(url), json={"bookmark": None})).status_code == 422
    await mark(logged_in, url, position)
    [item] = await listings(logged_in)
    async with session_scope() as db:
        msg = await db.get_one(Message, item["message_id"])
        msg.delivery_confirmed_at = None
    assert (await logged_in.client.get(url)).status_code == 404
    await mark(logged_in, url, [4, 5], position, status=404)


async def test_expiry_closes_the_bookmark_along_with_the_edition(logged_in, edition, route, monkeypatch):
    url = link(edition, await allow(logged_in, edition))
    monkeypatch.setattr(worker, "_MEMORY_ROUTER", Choices("draft"))
    await worker.handle_scheduled_contact({})
    await mark(logged_in, url, [2, 5])
    route.now += timedelta(hours=2)
    assert (await logged_in.client.get(url)).status_code == 404
    await mark(logged_in, url, [4, 5], [2, 5], status=404)
