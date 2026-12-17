"""Use the actual knowledge form endpoints to supply material to just the owner's work."""

from datetime import timedelta

import pytest

from ling.domains.knowledge.service import KnowledgeService
from ling.infra.db import session_scope
from ling.infra.models import utcnow
from ling.kernel.independent_activity import search_observation
from tests.integration.test_work import get, post
from tests.integration.test_work_branches import decide
from tests.integration.test_work_conditions import tick, waiting
from tests.integration.test_work_preservation import fact


async def add(e, body, *, visibility="public", source="user_statement"):
    result = await e.client.post(
        "/v1/knowledge",
        json=dict(
            topic="lilac",
            claim=body,
            visibility=visibility,
            source_kind=source,
            source_url="https://archive.example.test/lilac" if source != "user_statement" else None,
        ),
    )
    assert result.status_code == 200, result.text
    return result.json()


async def patch(e, item, code=200, **fields):
    url = "/v1/knowledge/" + item["item_id"]
    res = await e.client.patch(url, json={"expected_updated_at": item["updated_at"], **fields})
    assert res.status_code == code, res.text
    return res.json()


@pytest.mark.parametrize(
    "source", ["verified_source", "user_statement", "external_observation", "file"]
)
async def test_owner_can_supply_an_update_without_publishing_private_or_other_peoples_knowledge(
    logged_in, source
):
    e = logged_in
    wid, initial = await waiting(e)
    private = await add(e, "家庭地址只留私聊", visibility="subject_private")
    async with session_scope() as db:
        svc = KnowledgeService(db)
        other = await svc.add(
            topic="lilac",
            claim="其他主体的事项",
            source_kind="user_statement",
            source_url=None,
            owner_subject_id="subj_other",
            visibility="public",
        )
        assert other.item_id != private["item_id"]
    t = utcnow() + timedelta(minutes=2)
    await tick(e, t)
    assert (await get(e, wid))["spent"] == initial["spent"]
    if source == "file":
        imported = await e.client.post(
            "/v1/knowledge/import",
            json={"filename": "lilac.md", "content": "# lilac\n四月末花期", "visibility": "public"},
        )
        assert imported.status_code == 200, imported.text
        item = imported.json()["items"][0]
    else:
        item = await add(e, "四月末花期", source=source)
    t += timedelta(minutes=2)
    awake = await tick(e, t, dict(action="search", text="lilac"))
    assert awake["上一步观察"] == {"knowledge_changed": True, "query": "lilac"}
    view = await tick(e, t + timedelta(seconds=1), dict(action="ask", text="要去看吗"))
    assert "其他主体的事项" not in str(view) and "家庭地址" not in str(view)
    rows = view["上一步观察"]["items"]
    assert len(rows) == 1 and "四月末花期" in rows[0]["excerpt"]
    assert rows[0]["id"] == item["item_id"] and rows[0]["origin"] == "owner"
    assert rows[0]["source_kind"] == ("user_statement" if source == "file" else source)
    assert item["visibility"] == "public" and item["editable"] and item["updated_at"]
    assert private["visibility"] == "subject_private"
    async with session_scope() as db:
        assert not (await search_observation(db, "lilac"))["items"]
        svc = KnowledgeService(db)
        own = [h.claim for h in await svc.search("lilac", subject_id=e.subject_id)]
        assert "四月末花期" in own and "家庭地址只留私聊" in own
        assert [h.claim for h in await svc.search("lilac", subject_id="subj_other")] == [
            "其他主体的事项"
        ]


@pytest.mark.parametrize("update", ["edit", "withdraw", "restore", "delete"])
async def test_owner_revision_rechecks_before_any_reply_and_regrant_does_not_reuse_a_draft(
    logged_in, update
):
    e = logged_in
    item = await add(e, "改前花期")
    wid = (await post(e, dict(objective="花期短篇")))["id"]
    await decide(e, "write", text="独立开头")
    first = (await get(e, wid))["latest"]
    await decide(e, "search", text="lilac")
    view = await decide(e, "write", text="改前花期故事")
    assert "改前花期" in str(view)
    old = (await get(e, wid))["latest"]
    await decide(e, "ask", text="改前花期要调整吗")
    if update == "edit":
        await patch(e, item, claim="最新开花时间")
    elif update == "delete":
        res = await e.client.delete("/v1/knowledge/" + item["item_id"])
        assert res.is_success
    else:
        disabled = await patch(e, item, visibility="subject_private")
        if update == "restore":
            await patch(e, disabled, visibility="public")
    assert (await get(e, wid))["sources_changed"]
    await get(e, wid, f"/artifacts/{old}", 404)
    t = utcnow() + timedelta(minutes=5)
    first_view = await tick(e, t, dict(action="search", text="lilac"))
    assert "改前花期" not in str(first_view)
    assert first_view["已读回的最新稿"]["ref"] == first
    next_view = await tick(e, t + timedelta(seconds=1), dict(action="ask", text="需要取材吗"))
    items = next_view["上一步观察"]["items"]
    assert bool(items) == (update in {"edit", "restore"})
    assert ("最新开花时间" in str(items)) == (update == "edit")
    await get(e, wid, f"/artifacts/{old}", 404)


async def test_visibility_can_be_changed_without_losing_a_concurrent_edit(logged_in):
    e = logged_in
    shared = await fact("lilac", "共有花期")
    mine = await add(e, "原文", visibility="subject_private")
    res = await e.client.get("/v1/knowledge")
    rows = {r["item_id"]: r for r in res.json()["items"]}
    assert rows[mine["item_id"]]["editable"] and not rows[shared]["editable"]
    assert rows[shared]["visibility"] == "public"
    assert "owner_subject_id" not in str(rows)
    await patch(e, rows[shared], code=404, visibility="subject_private")
    newer = await patch(e, mine, claim="新内容")
    await patch(e, mine, code=409, visibility="public")
    wid = (await post(e, dict(objective="花期")))["id"]
    await decide(e, "search", text="lilac")
    view = await decide(e, "wait", condition="knowledge_changed")
    assert "共有花期" in str(view) and "新内容" not in str(view)
    changed = await patch(e, newer, visibility="public")
    assert changed["claim"] == "新内容"
    t = utcnow() + timedelta(minutes=3)
    await tick(e, t, dict(action="search", text="lilac"))
    view = await tick(e, t + timedelta(seconds=1), dict(action="ask", text="还需要吗"))
    assert "新内容" in str(view)
    assert (await get(e, wid))["state"] == "input"


async def test_two_editors_start_from_the_same_visible_draft(logged_in):
    import asyncio

    e = logged_in
    item = await add(e, "开花时间未定", visibility="subject_private")
    url = "/v1/knowledge/" + item["item_id"]
    stamp = item["updated_at"]
    results = await asyncio.gather(
        *(
            e.client.patch(
                url, json={"expected_updated_at": stamp, "claim": body, "visibility": scope}
            )
            for body, scope in [("四月初", "subject_private"), ("五月末", "public")]
        )
    )
    assert sorted(r.status_code for r in results) == [200, 409]
    accepted = next(r.json() for r in results if r.is_success)
    after = await e.client.get("/v1/knowledge")
    assert after.json()["items"] == [accepted]
    assert (accepted["claim"], accepted["visibility"]) in {
        ("四月初", "subject_private"),
        ("五月末", "public"),
    }
    assert accepted["updated_at"] != stamp


async def test_owner_grant_only_applies_to_own_tasks_and_direct_context(logged_in):
    from ling.domains.audience import AudienceSnapshot, IsolationMode

    e = logged_in
    await add(e, "本人可用")
    await add(e, "只在私聊", visibility="subject_private")
    await fact("lilac", "共享内容")
    async with session_scope() as db:

        async def claims(window, mode=IsolationMode.continuous):
            audience = AudienceSnapshot(e.subject_id, "w", window, mode, 1, True)
            return {
                v.claim
                for v in await KnowledgeService(db).search_for_audience("lilac", audience=audience)
            }

        assert await claims("subject_private") == {"本人可用", "只在私聊", "共享内容"}
        assert await claims("group_scope") == {"共享内容"}
        assert not await claims("subject_private", IsolationMode.sealed)
        assert {
            v.claim
            for v in await KnowledgeService(db).search(
                "lilac", for_work=True, subject_id=e.subject_id
            )
        } == {"本人可用", "共享内容"}
        assert {
            v.claim
            for v in await KnowledgeService(db).search("lilac", for_work=True, subject_id=None)
        } == {"共享内容"}


async def test_same_scope_stale_delete_cannot_erase_new_knowledge(logged_in):
    e = logged_in
    entry = await add(e, "原文")
    url = "/v1/knowledge/" + entry["item_id"]
    updated = await patch(e, entry, claim="船期已更正", visibility="subject_private")

    async def remove(item):
        return await e.client.delete(url, params={"expected_updated_at": item["updated_at"]})

    res = await remove(entry)
    assert res.status_code == 409
    assert (await e.client.get("/v1/knowledge")).json()["items"] == [updated]
    assert (await remove(updated)).status_code == 200
    assert (await e.client.get("/v1/knowledge")).json()["items"] == []
    assert (await remove(updated)).status_code == 404


@pytest.mark.parametrize("change", ["new", "edit"])
async def test_changed_material_can_displace_older_equal_ranked_entries(logged_in, change):
    e = logged_in
    earlier = await add(e, "最初一稿")
    for i in range(3):
        await add(e, f"记事{i}")
    wid = (await post(e, dict(objective="查开花时间")))["id"]
    await decide(e, "search", text="lilac")
    before = await decide(e, "wait", condition="knowledge_changed")
    if change == "edit":
        await patch(e, earlier, claim="补充花期")
    else:
        await add(e, "补充花期")
    t = utcnow() + timedelta(minutes=3)
    await tick(e, t, dict(action="search", text="lilac"))
    view = await tick(e, t + timedelta(seconds=1), dict(action="ask", text="记哪个"))
    assert "补充花期" not in str(before)
    assert "最初一稿" not in str(before["上一步观察"])
    assert [item["excerpt"] for item in view["上一步观察"]["items"]] == [
        "补充花期",
        "记事2",
        "记事1",
    ]
    assert (await get(e, wid))["state"] == "input"
