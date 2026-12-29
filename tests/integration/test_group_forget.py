"""Group cleanup is reviewed, source-specific and durable across new archive identifiers."""

from datetime import timedelta

import pytest
from sqlalchemy import select

from ling.domains.memory.group_jargon import save_manual_jargon
from ling.infra.db import session_scope
from ling.infra.group_identity import current_group
from ling.infra.group_jargon import GroupJargon
from ling.infra.models import (
    GroupArrival,
    GroupIntentionRow,
    GroupSource,
    MemoryImportForgetMarker,
    MemoryRow,
    MemorySourceForgetMarker,
    Message,
    utcnow,
)
from tests.integration.test_astrbot_memory_import import (
    GROUP_ID,
    HEADERS,
    PREFIX,
    _archive,
    _bind,
    _group_record,
    _record,
)
from tests.integration.test_group_directory import _add, _pair
from tests.integration.test_group_routing import _bot, _in
from tests.integration.test_platform_window_identity import _route

pytestmark = pytest.mark.w0_web


async def _preview(env, group, peer="97888"):
    url = f"/v1/groups/{group}/forget"
    result = await env.client.get(url)
    assert result.status_code == 200, result.text
    data = result.json()
    return url, data, {key: data[key] for key in ("revision", "token")} | {"confirm_group": peer}


async def test_stale_preview_and_late_arrival_across_accounts(logged_in):
    env = logged_in
    group, a, b = await _pair(env)
    other, _ = await _route(env, account="100001", group="97123")
    at = utcnow()
    first = await _add(env, a, "周五讨论画展", at)
    another = await _add(env, other, "另一个群的相同话题", at)
    async with session_scope() as db:
        await save_manual_jargon(db, "97888", "彩虹圈", {"meaning": "作者写的群背景"})
    url, _, old = await _preview(env, group)
    second = await _add(env, b, "换个画框", at)
    assert (await env.client.post(url, json=old)).status_code == 409
    url, preview, body = await _preview(env, group)
    assert preview["messages"] == 2 and preview["receivers"] == ["100001", "100002"]
    assert (await env.client.post(url, json={**body, "confirm_group": "97123"})).status_code == 409
    assert (await env.client.post(url, json=body, headers={"Origin": "https://other.invalid"})).status_code == 403
    response = await env.client.post(url, json=body)
    assert response.status_code == 200, response.text
    assert response.json()["generation"] == 1
    assert (await env.client.post(url, json=body)).status_code == 409
    async with session_scope() as db:
        assert set(await db.scalars(select(MemorySourceForgetMarker.message_id))) == {first, second}
        assert (await db.get_one(Message, first)).text == "周五讨论画展"
        assert (await db.get_one(Message, second)).memory_hidden_at
        assert not (await db.get_one(Message, another)).memory_hidden_at
        assert {r.window_id for r in await db.scalars(select(GroupIntentionRow))} == {a, b}
        assert await db.scalar(select(GroupJargon.term)) == "彩虹圈"
    bot, _ = _bot(False)
    early = await _in(env, bot, 606, "遗忘前的迟到消息", at=at - timedelta(minutes=1))
    assert early["decision"] == "record_only"
    late = await _in(env, bot, 607, "新一天的群消息", at=utcnow() + timedelta(seconds=5))
    assert late["decision"] != "record_only"
    async with session_scope() as db:
        assert set(await db.scalars(select(GroupArrival.reason))) == {"ordinary", "forgotten"}
        assert (await db.scalar(select(Message).where(Message.text == "遗忘前的迟到消息"))).memory_hidden_at
        assert not (await db.scalar(select(Message).where(Message.text == "新一天的群消息"))).memory_hidden_at


async def test_restore_and_changed_import_id_cannot_repopulate_group_or_touch_private(logged_in):
    env = logged_in
    await _bind(env)
    data = _archive(_group_record("one"), _group_record("two"), _record("private"))
    preview = await env.client.post(PREFIX + "/preview?include_group=true", content=data, headers=HEADERS)
    assert preview.status_code == 200 and preview.json()["accepted"] == 3, preview.text
    headers = {**HEADERS, "X-Ling-Import-Token": preview.json()["confirmation_token"]}
    result = await env.client.post(PREFIX + "/commit?include_group=true", content=data, headers=headers)
    assert result.status_code == 200, result.text
    async with session_scope() as db:
        wid = await db.scalar(select(GroupSource.window_id))
        group = await current_group(db, wid)
        private = await db.scalar(select(MemoryRow.id).where(MemoryRow.visibility == "subject_private"))
        keys = set(await db.scalars(select(MemoryRow.import_key).where(MemoryRow.visibility == "group_scope")))
        assert len(keys) == 2 and private
    url, review, body = await _preview(env, group.id, GROUP_ID)
    assert review["memories"] == 2
    result = await env.client.post(url, json=body)
    assert result.status_code == 200, result.text
    async with session_scope() as db:
        assert list(await db.scalars(select(MemoryRow.id))) == [private]
        assert keys <= set(await db.scalars(select(MemoryImportForgetMarker.source_key)))
    again = await env.client.post(PREFIX + "/preview?include_group=true",
        content=_archive(_group_record("two"), _group_record("changed-id"), _record("private")), headers=HEADERS)
    assert again.status_code == 200, again.text
    assert again.json()["skip_reasons"] == {"forgotten": 2} and again.json()["duplicates"] == 1


async def test_excluded_interval_is_not_erased(logged_in):
    env = logged_in
    group, a, _ = await _pair(env)
    first = await _add(env, a, "错误归进来的原件", utcnow())
    second = await _add(env, a, "实际属于这个群的原件", utcnow())
    path = f"/v1/groups/{group}"
    detail = (await env.client.get(path)).json()
    route = next(r for r in detail["sources"] if r["window_id"] == a)
    async with session_scope() as db:
        sequence = (await db.get_one(Message, first)).sequence
    corrected = await env.client.put(path + "/sources/" + route["id"], json={
        "revision": detail["revision"], "excluded": True, "start": sequence, "end": sequence,
    })
    assert corrected.status_code == 200, corrected.text
    url, review, body = await _preview(env, group)
    assert review["partial"] and review["messages"] == 1
    response = await env.client.post(url, json=body)
    assert response.status_code == 200, response.text
    async with session_scope() as db:
        assert not (await db.get_one(Message, first)).memory_hidden_at
        assert (await db.get_one(Message, second)).memory_hidden_at


async def test_forgetting_one_participant_preserves_others_even_in_owner_window(logged_in):
    from ling.domains.audience import AudienceSnapshot
    from ling.domains.memory.purge import purge_subject, request_purge
    from ling.infra.models import Subject

    env = logged_in
    gid, a, _ = await _pair(env)
    one = await _add(env, a, "蓝铃集合", utcnow())
    another = await _add(env, a, "青松开场", utcnow())
    async with session_scope() as db:
        db.add(Subject(id="visitor"))
        await db.flush()
        for term, key, sender in [("蓝铃集合", one, "visitor"), ("青松开场", another, env.subject_id)]:
            (await db.get_one(Message, key)).sender_subject_id = sender
            db.add(GroupJargon(id=key, group_id="97888", term=term, meaning=term, source="auto",
                               evidence={"group": gid, "window": a, "messages": [key]}))
        await db.flush()
        request = await request_purge(db, subject_id="visitor")
        await purge_subject(db, tombstone_id=request.tombstone_id)
    async with session_scope() as db:
        assert set(await db.scalars(select(GroupJargon.term))) == {"青松开场"}
        snapshot = await AudienceSnapshot.freeze(
            db, subject_id=env.subject_id, window_id=a, window_visibility="group_scope",
            whole_group_source_ids=frozenset((one, another)),
        )
        assert snapshot.whole_group_source_ids == {another}
        assert (await db.get_one(Message, one)).text == "蓝铃集合"
