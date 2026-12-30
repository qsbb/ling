"""An invitation, direct reply, deliberate one-shot permission and separate trial."""

import asyncio
import json
from datetime import timedelta

import pytest
from sqlalchemy import delete, select

from ling import worker
from ling.domains.work import service
from ling.infra.db import session_scope
from ling.infra.models import (
    ActorEvent,
    MemorySourceForgetMarker,
    Message,
    MessageAttachment,
    User,
    WorkRow,
)
from ling.infra.work_trial import WorkTrial
from ling.kernel.work import restore, trial_runtime
from tests.integration.test_life_creation import LAST, NOTE
from tests.integration.test_scheduled_contact import _clock
from tests.integration.test_work import Model, get
from tests.integration.test_work_invitation import Choices, _revoke, allow, link, listings
from tests.integration.test_work_invitation import edition as edition
from tests.integration.test_work_invitation import motive_gap as motive_gap
from tests.integration.test_work_invitation import private_days as private_days
from tests.integration.test_work_invitation import route as route
from tests.integration.test_work_invitation import yesterday as yesterday
from tests.integration.test_work_invitation_feedback import _web

pytestmark = pytest.mark.w0_web
QUOTED = "接了一小片月亮"
ADVICE = "最后能只听见水声吗？"
NEW = "瓷沿上只剩雨声"
EDIT = dict(action="revise", edits=[{"before": QUOTED, "after": NEW}], note="先试试只留下声音。")


@pytest.fixture
async def mailed(logged_in, edition, route, monkeypatch):
    grant = await allow(logged_in, edition, expires_at=(route.now + timedelta(days=3)).isoformat())
    monkeypatch.setattr(worker, "_MEMORY_ROUTER", Choices("draft"))
    await worker.handle_scheduled_contact({})
    [item] = await listings(logged_in)
    route.now += timedelta(hours=2)
    _clock(monkeypatch, route.now)
    path = link(edition, grant).replace("?", "/trial?")
    return path, item["message_id"], grant


def _body(msg):
    return dict(confirm="one_trial_of_this_edition", reply_id=msg["id"], expected=msg["expected"])


@pytest.fixture
async def offered(logged_in, route, mailed):
    path, parent, grant = mailed
    reply = await _web(logged_in, route, "「" + QUOTED + "」\n" + ADVICE, quote=parent)
    menu = await listings(logged_in, path)
    assert menu["choices"], menu
    [choice] = menu["choices"]
    assert choice["id"] == reply and choice["quote"] == QUOTED and choice["comment"] == ADVICE
    return path, _body(choice)


async def _confirm(env, offered, *, code=202):
    path, command = offered
    res = await env.client.post(path, json=command)
    assert res.status_code == code, res.text
    return res.json()


async def _step(route, writer):
    return await trial_runtime.advance(worker.get_settings(), writer, clock=lambda: route.now)


async def _discard(env, path, ident, *, code=200):
    res = await env.client.delete(path.replace("?", f"/{ident}?"))
    assert res.status_code == code, res.text


async def test_trial_composes_the_private_persona_as_a_single_text_field(logged_in, route, offered, monkeypatch):
    from ling.kernel.work import boundaries

    original = boundaries.persona_view

    async def with_profile(db, cfg):
        persona, version = await original(db, cfg)
        return {**persona, "适用设定": ["偏爱长句（仅限独白）", "会画纸笺"]}, version

    monkeypatch.setattr(boundaries, "persona_view", with_profile)
    await _confirm(logged_in, offered)
    writer = Model(EDIT)
    assert await _step(route, writer)
    [view] = writer.inputs
    assert view["你的角色"]["适用设定"] == "偏爱长句（仅限独白）\n会画纸笺"
    assert view["原定稿"] == LAST and view["读者写的话"] == ADVICE


async def test_one_observed_edition_and_one_reply_do_not_reopen_the_original(
    logged_in, route, edition, offered, mailed,
):
    env = logged_in
    path, command = offered
    wid, data = edition
    original = await get(env, wid)
    async with session_scope() as db:
        timestamp = (await db.get_one(WorkRow, wid)).updated_at
        count = len((await db.scalars(select(Message.id))).all())
    writer = Model(EDIT)
    assert not await _step(route, writer)
    pending = await _confirm(env, offered)
    assert pending["state"] == "pending"
    assert (await listings(env, path))["trial"]["state"] == "pending"
    assert await _step(route, writer)
    [view] = writer.inputs
    assert view["原定稿"] == LAST and view["读者写的话"] == ADVICE and view["读者引用的原文"] == QUOTED
    assert NOTE not in json.dumps(view, ensure_ascii=False)
    assert not await _step(route, writer)
    trial = (await listings(env, path))["trial"]
    assert trial["id"] == pending["id"] and trial["state"] == "revise", trial
    assert trial["reply"]["id"] == command["reply_id"] and trial["note"] == EDIT["note"]
    [(start, end, after)] = trial["changes"]
    assert LAST[start:end] == QUOTED and after == NEW
    assert await get(env, wid) == original
    assert (await get(env, wid, f"/artifacts/{data['ref']}"))["body"] == LAST
    assert (await listings(env, link(edition, mailed[2])))["body"] == LAST
    async with session_scope() as db:
        row = await db.get_one(WorkTrial, wid)
        assert row.sealed and NEW not in row.sealed and ADVICE not in row.sealed
        assert (await db.get_one(WorkRow, wid)).updated_at == timestamp
        assert len((await db.scalars(select(Message.id))).all()) == count
    await _discard(env, path, trial["id"])
    await _confirm(env, offered, code=409)
    assert "trial" not in await listings(env, path)
    assert (await listings(env, link(edition, mailed[2])))["body"] == LAST


async def test_select_an_earlier_seen_reply_without_passing_other_conversation_or_changing_bookmark(
    logged_in, route, edition, offered, mailed, monkeypatch,
):
    env = logged_in
    path, _ = offered
    parent = mailed[1]
    await _web(env, route, "「" + QUOTED + "」", quote=parent, key="quote-only")
    newer = "也想听到一点风声。"
    await _web(env, route, newer, quote=parent, key="newer")
    [latest, earlier] = (await listings(env, path))["choices"]
    assert latest["comment"] == newer and "quote" not in latest
    assert earlier["comment"] == ADVICE
    await _confirm(env, offered, code=409)
    await _confirm(env, (path, _body(earlier)))
    bookmark = link(edition, mailed[2]).replace("?", "/bookmark?")
    saved = await env.client.put(bookmark, json={"expected": None, "bookmark": [0, 2]})
    assert saved.status_code == 200, saved.text
    chat = "顺便说一下，晚上要去摘桃子。"
    await _web(env, route, chat, key="chat")
    route.now += timedelta(days=1)
    _clock(monkeypatch, route.now)
    writer = Model(dict(action="keep", note="我喜欢原来的月亮。"))
    assert await _step(route, writer)
    [view] = writer.inputs
    assert newer not in str(view) and chat not in str(view) and "bookmark" not in str(view)
    result = (await listings(env, path))["trial"]
    assert result["state"] == "keep" and not result["changes"]
    assert result["reply"]["comment"] == ADVICE
    await _discard(env, path, result["id"])
    assert (await listings(env, link(edition, mailed[2])))["bookmark"] == [0, 2]


async def test_a_new_reply_before_writing_halts_the_old_attempt_without_automatic_substitution(
    logged_in, route, offered, mailed,
):
    path, _ = offered
    await _confirm(logged_in, offered)
    await _web(logged_in, route, "我改主意了，别改啦。", quote=mailed[1], key="changed")
    model = Model(EDIT)
    await _step(route, model)
    assert not model.inputs
    old = (await listings(logged_in, path))["trial"]
    assert old["state"] == "changed" and "changes" not in old
    await _discard(logged_in, path, old["id"])
    [latest, _] = (await listings(logged_in, path))["choices"]
    fresh = await _confirm(logged_in, (path, _body(latest)))
    await _discard(logged_in, path, old["id"], code=409)
    assert fresh["id"] != old["id"]
    assert await _step(route, Model(dict(action="skip")))
    assert (await listings(logged_in, path))["trial"]["state"] == "skip"


async def test_only_the_verified_owner_in_the_original_chat_can_use_this_reply(
    logged_in, route, edition, offered, mailed,
):
    from tests.integration.test_life_timeline import _create_member, _login, _member_client

    env, (path, command) = logged_in, offered
    other = await _create_member()
    foreign = {"Origin": "https://unrelated.invalid"}
    assert (await env.client.post(path, json=command, headers=foreign)).status_code == 403
    for change in ({"confirm": "read"}, {"body": "指定稿子"}, {"reply_id": mailed[1]}):
        res = await env.client.post(path, json={**command, **change})
        assert res.status_code in {409, 422}
    pending = await _confirm(env, offered)
    assert await _step(route, Model(EDIT))
    for wrong in (
        path.replace("/here/", "/elsewhere/"), path.replace(mailed[2]["grant"], "different"),
        path.replace(f"/{edition[1]['ref']}/trial", "/1/trial"),
        path.replace(edition[0], "another"), path.replace(f"/{edition[1]['revision']}/", "/732/"),
    ):
        assert (await env.client.get(wrong)).status_code == 404
        assert (await env.client.post(wrong, json=command)).status_code == 404
        await _discard(env, wrong, pending["id"], code=404)
    deletion = path.replace("?", f"/{pending['id']}?")
    assert (await env.client.delete(deletion, headers=foreign)).status_code == 403
    async with _member_client(env) as guest:
        await _login(guest)
        for status in (403, 404):
            if status == 404:
                async with session_scope() as db:
                    stranger = (await db.scalars(select(User).where(User.subject_id == other))).one()
                    stranger.role = "owner"
                await _login(guest)
            assert (await guest.get(path)).status_code == 404
            assert (await guest.post(path, json=command, headers={"Origin": "http://testserver"})).status_code == status
            assert (await guest.delete(deletion, headers={"Origin": "http://testserver"})).status_code == status
    assert NEW in str(await listings(env, path))
    await _discard(env, path, pending["id"])


async def test_concurrent_approval_and_worker_retry_never_spend_the_same_permission_twice(
    logged_in, route, offered,
):
    path, body = offered
    results = await asyncio.gather(*(logged_in.client.post(path, json=body) for _ in range(2)))
    assert sorted(r.status_code for r in results) == [202, 409]
    started, finish = asyncio.Event(), asyncio.Event()

    async def wait_for_worker():
        started.set()
        await finish.wait()
        return EDIT

    writer = Model(wait_for_worker)
    job = asyncio.create_task(_step(route, writer))
    try:
        await asyncio.wait_for(started.wait(), timeout=5)
        route.now += timedelta(seconds=100)  # 仍在默认请求时限内。
        assert not await _step(route, writer)
        assert (await listings(logged_in, path))["trial"]["state"] == "writing"
    finally:
        finish.set()
        assert await job
    assert len(writer.inputs) == 1
    assert (await listings(logged_in, path))["trial"]["state"] == "revise"


@pytest.mark.parametrize("loss", ["trial", "grant", "reply", "unheard", "purge", "account"])
async def test_queue_rechecks_before_provider(logged_in, route, offered, edition, mailed, loss):
    path, command = offered
    start = await _confirm(logged_in, offered)

    class Queued(Model):
        async def stream(self, config, **options):
            assert options["allow_fallback"] is False and not options.get("tools")
            assert options["profile"] == "life.action"
            recheck = options["recheck_authorization"]
            await recheck()
            if loss == "trial":
                await _discard(logged_in, path, start["id"])
            elif loss == "grant":
                assert (await _revoke(logged_in, edition, mailed[2])).status_code == 200
            else:
                async with session_scope() as db:
                    msg = await db.get_one(Message, command["reply_id"])
                    if loss == "reply":
                        msg.text = "我已经改主意了。"
                    elif loss == "unheard":
                        msg.attention_state = "missed"
                    elif loss == "purge":
                        db.add(MemorySourceForgetMarker(
                            message_id=msg.id, turn_id=msg.turn_id, subject_id=logged_in.subject_id,
                            window_id="here", forgotten_at=route.now,
                        ))
                    else:
                        user = (await db.scalars(select(User).where(User.subject_id == logged_in.subject_id))).one()
                        user.disabled = True
            await recheck()
            async for item in super().stream(config, **options):
                yield item

    writer = Queued(EDIT)
    assert await _step(route, writer)
    assert not writer.inputs
    async with session_scope() as db:
        row = await db.get(WorkTrial, edition[0])
        assert not row or (row.state == "changed" and not row.sealed)


@pytest.mark.parametrize("loss", ["cancel", "newer", "forget", "close", "restore", "withdrawn_original"])
async def test_inflight_output_cannot_give_itself_new_permission(logged_in, route, offered, edition, mailed, loss):
    path, command = offered
    pending = await _confirm(logged_in, offered)

    async def change():
        if loss == "cancel":
            await _discard(logged_in, path, pending["id"])
            [choice] = (await listings(logged_in, path))["choices"]
            await _confirm(logged_in, (path, _body(choice)))
        elif loss == "newer":
            await _web(logged_in, route, "我还想自己想想。", quote=mailed[1], key="change")
        elif loss == "close":
            url = link(edition, mailed[2]).replace("?", "/withdraw?")
            assert (await logged_in.client.post(url, json={})).status_code == 200
        else:
            async with session_scope() as db:
                if loss == "restore":
                    await restore.quarantine(db, {})
                elif loss == "withdrawn_original":
                    (await db.get_one(Message, mailed[1])).recalled_at = route.now
                else:
                    msg = await db.get_one(Message, command["reply_id"])
                    await service.forget_subject(db, logged_in.subject_id, window_id="here", turn_id=msg.turn_id)
        return EDIT

    writer = Model(change)
    assert await _step(route, writer)
    assert len(writer.inputs) == 1
    async with session_scope() as db:
        trial = await db.get(WorkTrial, edition[0])
        if loss == "cancel":
            assert trial.id != pending["id"] and trial.state == "pending"
        elif loss in {"newer", "withdrawn_original"}:
            assert trial.state == "changed" and not trial.sealed
        else:
            assert trial is None
    assert NEW not in (await logged_in.client.get(path)).text


async def test_seen_receipt_and_raw_text_required_even_for_the_correct_invitation(
    logged_in, route, mailed, offered,
):
    env = logged_in
    path, body = offered
    mid = body["reply_id"]

    async def removed():
        listing = await listings(env, path)
        assert not listing["choices"] and ADVICE not in str(listing)

    async def replace(field, replacement):
        async with session_scope() as db:
            msg = await db.get_one(Message, mid)
            prior = getattr(msg, field)
            setattr(msg, field, replacement)
        await removed()
        async with session_scope() as db:
            setattr(await db.get_one(Message, mid), field, prior)

    for target, replacement in (
        ("recalled_at", route.now), ("retracted_at", route.now), ("memory_hidden_at", route.now),
        ("attention_state", "missed"), ("attachments_json", [{"name": "私档"}]),
        ("context_sources", ["private"]), ("reply_to_message_id", None),
        ("origin", "simulated"), ("recovery_record_only", True),
        ("window_id", "elsewhere"), ("sender_subject_id", "someone-else"),
        ("state", "stopped"), ("text", "「" + QUOTED + "」"),
    ):
        await replace(target, replacement)
    async with session_scope() as db:
        db.add(MessageAttachment(id="attachment", message_id=mid, actor_id=env.settings.actor_id,
                                 window_id="here", ordinal=0, kind="file", platform_ref={}))
    await removed()
    async with session_scope() as db:
        await db.execute(delete(MessageAttachment).where(MessageAttachment.message_id == mid))
        turn_id = (await db.get_one(Message, mid)).turn_id
        event = (await db.scalars(select(ActorEvent).where(
            ActorEvent.causation_id == turn_id, ActorEvent.type == "turn.completed",
        ))).one()
        event.persona_id = "other"
    await removed()
    await _confirm(env, offered, code=409)


@pytest.mark.parametrize("loss", ["edit", "forget", "delete", "purge", "restore", "expires", "receipt", "grant"])
async def test_no_future_read_after_loss_including_finished_trials(logged_in, edition, route, mailed, offered, loss):
    path, body = offered
    await _confirm(logged_in, offered)
    assert await _step(route, Model(EDIT))
    assert NEW in str(await listings(logged_in, path))
    if loss == "grant":
        assert (await _revoke(logged_in, edition, mailed[2])).status_code == 200
    elif loss == "expires":
        route.now += timedelta(days=3)
        assert not await _step(route, Model())
    else:
        async with session_scope() as db:
            msg = await db.get_one(Message, body["reply_id"])
            if loss == "restore":
                await restore.quarantine(db, {})
            elif loss == "edit":
                msg.text = "这一稿不要改。"
            elif loss == "delete":
                await db.delete(msg)
            elif loss == "receipt":
                (await db.get_one(Message, mailed[1])).delivery_confirmed_at = None
            elif loss == "purge":
                await service.forget_subject(db, logged_in.subject_id)
            else:
                from ling.kernel.forget_source import apply_source_forget

                await apply_source_forget(
                    db, subject_id=logged_in.subject_id, window_id="here", message_id=msg.id,
                    turn_id=msg.turn_id, forgotten_at=route.now,
                )
    result = await logged_in.client.get(path)
    assert NEW not in result.text and EDIT["note"] not in result.text
    if loss in {"receipt", "restore", "grant", "expires"}:
        assert result.status_code == 404
    else:
        assert result.status_code == 200
        assert (await listings(logged_in, link(edition, mailed[2])))["body"] == LAST
    if loss not in {"edit", "receipt"}:
        async with session_scope() as db:
            assert not await db.get(WorkTrial, edition[0])


@pytest.mark.parametrize(("reply", "state"), [
    ({}, "failed"),
    (dict(action="revise", text=LAST), "invalid"),
    (dict(action="send", text=NEW), "invalid"),
    (dict(action="keep", note="我想保留这样的结尾。"), "keep"),
    (dict(action="skip"), "skip"),
    (dict(action="revise", text="天色落在窗台。"), "revise"),
])
async def test_incomplete_actions_do_not_look_like_a_decision(logged_in, route, offered, reply, state):
    await _confirm(logged_in, offered)
    writer = Model(reply)
    assert await _step(route, writer)
    result = (await listings(logged_in, offered[0]))["trial"]
    assert result["state"] == state
    assert bool(result.get("changes")) == (state == "revise")
    assert not await _step(route, writer)
    assert len(writer.inputs) == 1


async def test_a_lost_worker_does_not_spend_the_approval_again(logged_in, route, offered):
    await _confirm(logged_in, offered)
    async with session_scope() as db:
        assert await trial_runtime._claim(db, worker.get_settings(), route.now)
    assert (await listings(logged_in, offered[0]))["trial"]["state"] == "writing"
    route.now += timedelta(hours=1)
    writer = Model(EDIT)
    assert not await _step(route, writer)
    assert not writer.inputs
    assert (await listings(logged_in, offered[0]))["trial"]["state"] == "interrupted"


async def test_existing_work_loop_runs_only_after_the_role_is_free(
    logged_in, route, offered, monkeypatch,
):
    from ling.kernel.work import boundaries, runtime

    await _confirm(logged_in, offered)
    assert not await _step(route, None)
    stop = asyncio.Event()

    async def finish():
        stop.set()
        return EDIT

    async def resting(*args):
        return None

    writer = Model(finish)
    with monkeypatch.context() as patch:
        patch.setattr(boundaries, "attention", resting)
        assert not await _step(route, writer)
        assert not writer.inputs
    assert (await listings(logged_in, offered[0]))["trial"]["state"] == "pending"
    actual = trial_runtime.advance

    async def simulated_clock(settings, router):
        return await actual(settings, router, clock=lambda: route.now)

    monkeypatch.setattr(trial_runtime, "advance", simulated_clock)
    await asyncio.wait_for(runtime._parent(stop, worker.get_settings(), lambda: writer), timeout=8)
    assert len(writer.inputs) == 1
    assert (await listings(logged_in, offered[0]))["trial"]["state"] == "revise"


@pytest.mark.parametrize("change", ["stop", "work", "author", "model", "draft", "source"])
async def test_authority_changes_before_claim_do_not_transfer_to_the_next_configuration(
    logged_in, route, offered, edition, monkeypatch, change,
):
    from dataclasses import replace

    from ling.infra.models import WorkEvent, WorkPolicy
    from ling.kernel import solitude
    from ling.kernel.tool_view import EMERGENCY_STOP_FILENAME, EmergencyStopRegistry
    from ling.kernel.work import boundaries

    await _confirm(logged_in, offered)
    if change == "stop":
        stop = EmergencyStopRegistry(worker.get_settings().data_dir / EMERGENCY_STOP_FILENAME)
        stop.activate("here")
        stop.clear("here")
    elif change == "work":
        async with session_scope() as db:
            policy = await db.get(WorkPolicy, logged_in.settings.actor_id)
            if policy:
                policy.revision += 1
            else:
                db.add(WorkPolicy(actor_id=logged_in.settings.actor_id, revision=1, options={}))
    elif change == "author":
        async def different(*args):
            return {"角色": "另一版"}, "another"

        monkeypatch.setattr(boundaries, "persona_view", different)
    elif change == "model":
        original = solitude.config

        async def republished(*args):
            old = await original(*args)
            return replace(old, revision=old.revision + 1)

        monkeypatch.setattr(solitude, "config", republished)
    else:
        async with session_scope() as db:
            work = await db.get_one(WorkRow, edition[0])
            if change == "draft":
                event = await db.get_one(WorkEvent, (work.id, work.progress["verified"]))
                event.data = {**event.data, "body": LAST + "又一片月亮。"}
            else:
                source = work.source
                work.source = {**source, "inspiration": {**source["inspiration"], "revision": -1}}
    writer = Model(EDIT)
    await _step(route, writer)
    assert not writer.inputs
    async with session_scope() as db:
        row = await db.get_one(WorkTrial, edition[0])
        assert row.state == "changed" and not row.sealed


async def test_truncated_provider_output_is_not_a_completed_trial(logged_in, route, offered):
    from ling.models.router import StreamOutcome
    from ling.ports.model import ModelChunk

    class Partial:
        async def stream(self, *args, **kwargs):
            yield ModelChunk(delta=json.dumps(EDIT)), StreamOutcome()
            yield ModelChunk(done=True, finish_reason="length"), StreamOutcome()

    await _confirm(logged_in, offered)
    assert await _step(route, Partial())
    result = (await listings(logged_in, offered[0]))["trial"]
    assert result["state"] == "failed" and not result.get("changes")


async def test_expiration_between_claim_and_immediate_model_use_is_checked_even_without_a_queue(
    logged_in, route, offered, monkeypatch,
):
    await _confirm(logged_in, offered)
    initial = trial_runtime._claim

    async def expires_at_commit(*args, **kwargs):
        claim = await initial(*args, **kwargs)
        assert claim
        route.now += timedelta(days=4)
        return claim

    monkeypatch.setattr(trial_runtime, "_claim", expires_at_commit)
    writer = Model(EDIT)
    assert await _step(route, writer)
    assert not writer.inputs
    assert (await logged_in.client.get(offered[0])).status_code == 404
