"""A dossier can point to a visible group original, without granting access to any new window."""

from __future__ import annotations

import pytest
from sqlalchemy import select

from ling.infra.db import session_scope
from ling.infra.models import (
    ActorAccount,
    GroupSource,
    IdempotencyKey,
    Message,
    Subject,
    Window,
    utcnow,
)
from ling.infra.platform_messages import FOCUSED_ACCOUNT_KEY
from tests.integration.test_group_directory import _add, _pair
from tests.integration.test_group_routing import _bot, _in

pytestmark = pytest.mark.w0_web


async def _records(env):
    gid, a, b = await _pair(env)
    bot, _ = _bot(False)
    for number, user, line in [(821, 23221, "纸船一"), (822, 23222, "同名的另一位"), (823, 23221, "纸船二")]:
        await _in(env, bot, number, line, sender=user)
    unknown = await _add(env, a, "没有平台发信人", utcnow())
    other = await _add(env, b, "来自不同接入", utcnow())
    async with session_scope() as db:
        rows = {r.external_account_id: r for r in await db.scalars(select(ActorAccount).where(
            ActorAccount.external_account_id.in_(["23221", "23222"]),
        ))}
        who = rows["23221"]
        for row in rows.values():
            (await db.get_one(Subject, row.subject_id)).display_name = "阿晴"
        (await db.get_one(Message, unknown)).sender_subject_id = who.subject_id
        db.add(IdempotencyKey(id="test-foreign", scope=FOCUSED_ACCOUNT_KEY, key=other,
                              result_ref=who.external_account_id))
        return gid, a, b, who.subject_id, who.id, rows["23222"].id


async def _links(env, subject, speaker):
    detail = await env.client.get(f"/v1/accounts/subjects/{subject}/details?section=accounts")
    assert detail.status_code == 200
    account = next(row for row in detail.json()["items"] if row["account_id"] == speaker)
    return account.get("group_records", [])


async def test_dossier_group_links_use_the_original_account_and_preserve_filter_on_pages(logged_in):
    env = logged_in
    gid, a, b, subject, speaker, other = await _records(env)
    assert await _links(env, subject, speaker) == [{"group_id": gid, "window_id": a, "number": "97888"}]
    path = f"/v1/groups/{gid}/messages"
    first = await env.client.get(path, params={"speaker": speaker, "limit": 1})
    assert first.status_code == 200
    assert [m["text"] for m in first.json()["messages"]] == ["纸船二"]
    cursor = first.json()["next_before"]
    assert cursor
    page = await env.client.get(path, params={"speaker": speaker, "before": cursor})
    assert [m["text"] for m in page.json()["messages"]] == ["纸船一"]
    assert (await env.client.get(path, params={"before": cursor, "speaker": other})).status_code == 404
    assert (await env.client.get(path, params={"before": cursor})).status_code == 404
    for filters in ({"source": b}, {"search": "同名"}, {"speaker": "unknown"}):
        response = await env.client.get(path, params={"speaker": speaker, **filters})
        assert response.json()["messages"] == []
    full = (await env.client.get(path)).json()
    assert len(full["messages"]) == 5


@pytest.mark.parametrize("loss", ["withdraw", "hidden", "correct", "foreign"])
async def test_account_links_and_open_pages_recheck_group_scope(logged_in, loss):
    env = logged_in
    gid, a, _, subject, speaker, _ = await _records(env)
    assert await _links(env, subject, speaker)
    path = f"/v1/groups/{gid}/messages"
    cursor = (await env.client.get(path, params={"speaker": speaker, "limit": 1})).json()["next_before"]
    assert cursor
    async with session_scope() as db:
        if loss == "foreign":
            db.add(Subject(id="another-login"))
            await db.flush()
            (await db.get_one(Window, a)).subject_id = "another-login"
        elif loss == "correct":
            source = (await db.scalars(select(GroupSource).where(GroupSource.window_id == a))).one()
            source.excluded = True
        else:
            for row in await db.scalars(select(Message).where(Message.window_id == a)):
                if loss == "withdraw":
                    row.recalled_at = utcnow()
                else:
                    row.memory_hidden_at = utcnow()
    assert await _links(env, subject, speaker) == []
    assert (await env.client.get(path, params={"speaker": speaker})).json()["messages"] == []
    assert (await env.client.get(path, params={"speaker": speaker, "before": cursor})).status_code == 404
    assert (await env.client.get(path)).json()["messages"]


async def test_prior_group_speech_opens_via_a_visible_current_source_after_partial_correction(logged_in):
    env = logged_in
    gid, a, b, subject, speaker, _ = await _records(env)
    url = f"/v1/groups/{gid}"

    async def exclude(window, *, start=None):
        detail = (await env.client.get(url)).json()
        source = next(s for s in detail["sources"] if s["window_id"] == window and s["end"] is None)
        response = await env.client.put(url + "/sources/" + source["id"], json={
            "revision": detail["revision"], "start": start, "excluded": True,
        })
        assert response.status_code == 200, response.text

    await exclude(a, start=3)
    remaining = await env.client.get(url + "/messages", params={"speaker": speaker})
    assert [(m["text"], m["window_id"]) for m in remaining.json()["messages"]] == [("纸船一", a)]
    link, = await _links(env, subject, speaker)
    record = (await env.client.get("/v1/sessions/" + link["window_id"])).json()
    assert record.get("group_id") == gid and link["window_id"] == b
    await exclude(b)
    assert not await _links(env, subject, speaker)
