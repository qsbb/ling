"""A timing gap is not a list of originals. Only verified older messages may enter the archive."""

from __future__ import annotations

import asyncio
from datetime import UTC, datetime, timedelta

import pytest
from sqlalchemy import func, select

from ling.infra.db import session_scope
from ling.infra.group_routing import eligible
from ling.infra.models import (
    ActorAccount,
    GroupArrival,
    GroupAssignment,
    GroupIdentity,
    MemoryRow,
    Message,
    Operation,
    Turn,
    utcnow,
)
from ling.ports.channel import ChannelError, ChannelErrorKind
from tests.integration.test_group_event_proof import _recall
from tests.integration.test_group_routing import _in
from tests.integration.test_onebot_group_transfer import _apply, _two

pytestmark = pytest.mark.w0_web


def _row(mid, when, body="错过的那条消息", **kwargs):
    return dict({
        "time": int(when.timestamp()), "self_id": 100002, "message_type": "group", "group_id": 97888,
        "message_id": mid, "user_id": 23001, "message": body, "raw_message": body,
        "sender": {"user_id": 23001, "nickname": "山茶"},
    }, **kwargs)


async def _prepare(env, monkeypatch):
    gid, _, wid, _, second, status = await _two(env, monkeypatch)
    await _apply(env, gid, "disconnect")
    await _in(env, second, 998, "第一条真实收件")
    await _apply(env, gid, "activate")
    at = utcnow().replace(microsecond=0) - timedelta(seconds=90)
    end = at + timedelta(seconds=70)
    start = end - timedelta(seconds=93)
    data = {"start": start.isoformat(), "end": end.isoformat(), "candidates": 18}
    page = [_row(1901, at), _row(1902, at), _row(1903, start - timedelta(seconds=1))]
    calls = []

    async def history(action, args):
        assert action == "get_group_msg_history" and args["group_id"] == 97888
        calls.append(args)
        return {"messages": page}

    monkeypatch.setattr(second, "_call", history)

    async def ask(action="preview", token="", *, expected=200, period=None):
        result = await env.client.post(f"/v1/onebot/instances/other/handover/{gid}/history/{action}",
                                       json={**(period or data), "token": token})
        assert result.status_code == expected, result.text
        return result.json()

    return gid, wid, second, status, at, page, calls, ask


async def _counts():
    async with session_scope() as db:
        return [await db.scalar(select(func.count()).select_from(model))
                for model in (Turn, Operation, ActorAccount, MemoryRow)]


@pytest.mark.parametrize("late_first", [False, True])
async def test_history_and_late_real_arrival_keep_one_copy_and_no_live_effects(logged_in, monkeypatch, late_first):
    env = logged_in
    gid, wid, second, _, instant, page, calls, ask = await _prepare(env, monkeypatch)
    original = await _counts()
    proof = await ask()
    assert proof["eligible"] == 2 and proof["local"]["stored"] == 0
    assert proof["native"] == 2 and proof["period"][2] == 18 and proof["coverage"] == "reached_start"
    assert "错过" not in str(proof) and len(calls) == 1
    if late_first:
        assert (await _in(env, second, 1901, "错过的那条消息", at=instant))["decision"] == "record_only"
    done, replay = await asyncio.gather(ask("archive", proof["token"]), ask("archive", proof["token"]))
    assert done == replay and done["added"] == (1 if late_first else 2)
    if not late_first:
        assert (await _in(env, second, 1901, "错过的那条消息", at=instant))["decision"] == "record_only"
    assert await ask("archive", proof["token"]) == done
    check = await ask()
    assert check["eligible"] == 0 and check["local"]["stored"] == 2, check
    assert check["local"]["archived"] == done["added"] and check["local"]["late"] == int(late_first)
    async with session_scope() as db:
        arrivals = list(await db.scalars(select(GroupArrival).where(GroupArrival.native_id.in_(("1901", "1902")))))
        assert len(arrivals) == 2 and all(not r.admitted and r.receiver == "100002" for r in arrivals)
        messages = list(await db.scalars(select(Message).where(Message.id.in_([r.message_id for r in arrivals]))))
        assert len(messages) == 2 and all(
            m.window_id == wid and m.platform_event_at == instant and m.platform_received_at > instant
            and m.recovery_record_only and not m.seen_at and not m.attention_state and not m.turn_id for m in messages
        )
        assert not await db.scalar(select(Message.id).where(Message.window_id == wid, eligible()))
    assert original == await _counts()
    listing = (await env.client.get(f"/v1/groups/{gid}/messages")).json()["messages"]
    assert sum(bool(m.get("history_only")) for m in listing) == done["added"]
    await _recall(env, second, 1902)
    check = await ask()
    assert check["eligible"] == 0 and check["counts"]["withdrawn"] == 1
    # A real message after the transfer is still admitted exactly once.
    live = utcnow() + timedelta(seconds=1)
    assert (await _in(env, second, 2000, at=live))["decision"] == "deferred_attention"
    assert (await _in(env, second, 2000, at=live))["duplicate"]


async def test_recheck_refuses_replaced_original_new_login_unverified_and_withdrawn_ones(logged_in, monkeypatch):
    env = logged_in
    gid, wid, second, status, at, page, calls, ask = await _prepare(env, monkeypatch)
    page.extend([
        _row(1999, at, message_type="private"), _row(2000, at, self_id=100001),
        _row(2001, at, "Ling验证-abcdefghijklmnopqrstuvwx"), _row(2002, at, group_id=12233),
        _row(2003, at), _row(2003, at, "另一条"), _row(2004, at, deleted=True),
    ])
    preview = await ask()
    assert preview["eligible"] == 2
    status["other"] = False
    await ask("archive", preview["token"], expected=409)
    assert len(calls) == 1
    status["other"] = True
    page[0] = _row(1901, at, "另一条")
    await ask("archive", preview["token"], expected=409)
    page[0] = _row(1901, at)
    await _recall(env, second, 1901)
    page.append(_row(2222, at, "预览后新增"))
    accepted = await ask("archive", preview["token"])
    assert accepted["added"] == 1 and accepted["skipped"] == 1
    async with session_scope() as db:
        assert set(await db.scalars(select(GroupArrival.native_id).where(
            GroupArrival.reason == "history",
        ))) == {"1902"}


async def test_history_probe_never_claims_post_handoff_native_id_or_forgotten_source(logged_in, monkeypatch):
    env = logged_in
    gid, wid, second, status, at, page, calls, ask = await _prepare(env, monkeypatch)
    from ling.infra.group_identity import forget_through

    cut = at + timedelta(seconds=2)
    async with session_scope() as db:
        assignment = await db.scalar(select(GroupAssignment).where(GroupAssignment.ended_at.is_(None)))
        assignment.receivers = dict(assignment.receivers, boundary=cut.isoformat())
    page[1] = _row(1902, cut)
    preview = await ask()
    assert preview["eligible"] == 1 and preview["counts"]["live_range"] == 1
    async with session_scope() as db:
        forget_through(await db.get(GroupIdentity, gid), env.subject_id, at + timedelta(seconds=1))
    await ask("archive", preview["token"], expected=409)
    after = await ask()
    assert after["eligible"] == 0 and after["counts"]["forgotten"] == 1
    assert (await _in(env, second, 1902, at=cut))["decision"] == "deferred_attention"


async def test_unavailable_history_records_only_an_unresolved_gap_without_inventing_candidates(logged_in, monkeypatch):
    env = logged_in
    gid, _, second, _, _, _, _, ask = await _prepare(env, monkeypatch)

    async def unavailable(*args, **kwargs):
        raise ChannelError(ChannelErrorKind.unsupported, "平台不提供历史")

    monkeypatch.setattr(second, "_call", unavailable)
    before = await _counts()
    check = await ask()
    assert check["coverage"] == "unavailable" and check["native"] == check["eligible"] == 0
    await ask("archive", check["token"], expected=409)
    record = await ask("record", check["token"])
    assert record["state"] == "recorded" and record["added"] == 0
    assert record["period"][2] == 18
    assert datetime.fromisoformat(record["period"][1]).tzinfo == UTC
    assert before == await _counts()
    journal = f"/v1/onebot/instances/other/handover/{gid}/records"
    report = (await env.client.get(journal)).json()
    assert report["receiver"] == "100002" and report["records"][0]["receipt"] == record["receipt"]
    assert report["records"][0]["period"][2] == 18 and "token" not in report["records"][0]
    prior = (await env.client.get(journal.replace("/other/", "/default/"))).json()
    assert prior["records"] == [] and prior["transition"]["to"]["instance"] == "other"


async def test_limited_history_keeps_incomplete_coverage_and_deduplicates_native_page_overlap(logged_in, monkeypatch):
    env = logged_in
    _, _, second, _, at, _, _, ask = await _prepare(env, monkeypatch)
    cursors = []

    async def paged(action, args):
        cursors.append(args.get("message_seq"))
        if not args.get("message_seq"):
            return {"messages": [_row(4002, at, message_seq=44), _row(4003, at, message_seq=45)]}
        return {"messages": [_row(4001, at, message_seq=43), _row(4002, at, message_seq=44)]}

    monkeypatch.setattr(second, "_call", paged)
    result = await ask()
    assert result["coverage"] == "partial" and cursors == [None, 44, 43]
    assert result["eligible"] == 3 and result["native"] == 3
    assert (await ask("archive", result["token"]))["added"] == 3


async def test_upgrade_needs_matching_native_and_account_proof_before_first_legacy_receipt(logged_in, monkeypatch):
    from ling.infra.models import IdempotencyKey
    from ling.infra.platform_messages import ONEBOT_VIEW_SOURCE_SCOPE, PLATFORM_MESSAGE_ID_SCOPE
    from tests.integration.test_group_directory import _add

    env = logged_in
    gid, _, wid, _, second, _ = await _two(env, monkeypatch)
    now = utcnow().replace(microsecond=0)
    old = now - timedelta(minutes=2)
    message_id = await _add(env, wid, "原版已有", now)
    async with session_scope() as db:
        db.add(IdempotencyKey(id="original", scope=PLATFORM_MESSAGE_ID_SCOPE, key=message_id, result_ref="987"))
        db.add(IdempotencyKey(id="source", scope=ONEBOT_VIEW_SOURCE_SCOPE, key=message_id, result_ref="100002:789:"))

    async def history(action, args):
        return {"messages": [_row(873, old), _row(874, old - timedelta(minutes=2))]}

    monkeypatch.setattr(second, "_call", history)
    root = f"/v1/onebot/instances/other/handover/{gid}/history/"
    data = dict(start=(old - timedelta(seconds=15)).isoformat(), end=now.isoformat())
    missing = (await env.client.post(root + "preview", json=data)).json()
    assert missing["eligible"] == 0 and not missing["cutoff"] and missing["counts"]["live_range"] == 1
    async with session_scope() as db:
        (await db.get_one(IdempotencyKey, "source")).result_ref = "100002:987:"
    proof = (await env.client.post(root + "preview", json=data)).json()
    assert proof["eligible"] == 1 and proof["cutoff"]
    result = await env.client.post(root + "archive", json=dict(data, token=proof["token"]))
    assert result.json()["added"] == 1
    async with session_scope() as db:
        assert not await db.scalar(select(GroupAssignment.id).where(GroupAssignment.ended_at.is_(None)))
        assert (await db.get_one(Message, message_id)).attention_state == "unseen"
    assert (await _in(env, second, 873, at=old))["decision"] == "record_only"
    assert (await env.client.post(root + "preview", json=data)).json()["eligible"] == 0
