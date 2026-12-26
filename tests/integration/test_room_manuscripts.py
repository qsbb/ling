"""The room holds only the role's own current, readable paper. No chat or delivery."""

from datetime import datetime
from zoneinfo import ZoneInfo

import pytest
from sqlalchemy import select

from ling import worker
from ling.infra.db import session_scope
from ling.infra.models import User, WorkEvent, WorkRow
from ling.kernel.work.runtime import advance
from ling.settings.user_preferences import save_user_timezone
from tests.integration.test_life_creation import (
    DRAFTS,
    FIRST,
    IDEA,
    LAST,
    NOTE,
    _choose,
    _erase,
    _one_work,
    _step,
)
from tests.integration.test_life_creation import private_days as private_days  # noqa: F401
from tests.integration.test_life_creation import yesterday as yesterday  # noqa: F401
from tests.integration.test_life_model_routing import publish
from tests.integration.test_life_motives import motive_gap as motive_gap  # noqa: F401
from tests.integration.test_life_timeline import TZ
from tests.integration.test_solitude import route as route  # noqa: F401
from tests.integration.test_work import Model, command, get, post
from tests.integration.test_work_invitation import _revoke, allow
from tests.integration.test_work_invitation import edition as edition  # noqa: F401

pytestmark = pytest.mark.w0_web
DESK = "/v1/life/manuscripts"


async def index(env):
    response = await env.client.get(DESK)
    assert response.status_code == 200, response.text
    assert response.headers["cache-control"] == "private, no-store"
    assert all(part not in response.text for part in (IDEA, FIRST, LAST, NOTE, "inspiration", "derived-"))
    data = response.json()
    assert set(data) == {"clock", "pages"}
    for page in data["pages"]:
        assert set(page) == {"kind", "id", "version", "at", "sealed"}
    return data


async def test_desk_starts_empty_and_requires_an_intact_local_save(logged_in, route, yesterday):
    env = logged_in
    cfg = worker.get_settings()
    async with session_scope() as db:
        await save_user_timezone(db, subject_id=env.subject_id, raw=TZ)
    empty = await index(env)
    assert empty["pages"] == []
    local = datetime.fromisoformat(empty["clock"])
    assert local == route.now and local.utcoffset() == route.now.astimezone(ZoneInfo(TZ)).utcoffset()
    folder = cfg.data_dir / "actor-workspaces" / cfg.actor_id
    folder.mkdir(parents=True)
    await _choose(env, route, {"action": "act", "ref": "m1"})
    assert (await index(env))["pages"] == []
    await _step(route, {"action": "save_work", "format": "md", "text": "# 私人题目\n" + FIRST})
    await _step(route, {"action": "finish"})
    [page] = (await index(env))["pages"]
    assert page["kind"] == "draft" and not page["sealed"]
    assert "私人题目" not in (await env.client.get(DESK)).text
    path = f"{DRAFTS}/{page['id']}?version={page['version']}"
    assert FIRST in (await env.client.get(path)).json()["text"]
    [file] = list(folder.iterdir())
    file.write_text("这份文件已由其他人替换。")
    assert (await index(env))["pages"] == []
    assert (await env.client.get(path)).status_code == 404


async def test_only_the_current_private_edition_can_be_opened_and_sealed(logged_in, route, yesterday):
    env = logged_in
    await _choose(env, route, {"action": "work", "ref": "m1"})
    wid = (await _one_work()).id
    assert (await index(env))["pages"] == []
    previous = None
    for text in (FIRST, LAST):
        assert await advance(worker.get_settings(), Model(dict(action="write", text=text, note=NOTE)),
                             clock=lambda: route.now)
        [page] = (await index(env))["pages"]
        assert page["id"] == wid and page["kind"] == "work" and not page["sealed"]
        ref = (await get(env, wid))["latest"]
        assert page["version"] == ref
        current = f"/artifacts/{ref}?current_creation=true"
        assert (await get(env, wid, current))["body"] == text
        if previous:
            await get(env, wid, previous, code=404)
            # Opening an older, still authorised draft in the workbench is unaffected.
            assert (await get(env, wid, previous.partition("?")[0]))["body"] == FIRST
        previous = current
    assert await advance(worker.get_settings(), Model(dict(action="submit", ref=ref, note="可以收尾了")),
                         clock=lambda: route.now)
    [final] = (await index(env))["pages"]
    assert final == {**page, "sealed": True}
    assert (await get(env, wid, current))["body"] == LAST
    await _erase(env, route, yesterday)
    assert (await index(env))["pages"] == []
    await get(env, wid, current, code=404)


@pytest.mark.parametrize("change", ["forget", "receipt", "persona", "memory", "role"])
async def test_old_room_cannot_restore_material(logged_in, route, yesterday, change):
    env = logged_in
    await _choose(env, route, {"action": "work", "ref": "m1"})
    wid = (await _one_work()).id
    assert await advance(worker.get_settings(), Model(dict(action="write", text=FIRST)), clock=lambda: route.now)
    [page] = (await index(env))["pages"]
    path = f"/artifacts/{page['version']}?current_creation=true"
    if change == "forget":
        await command(env, wid, "forget")
    elif change == "memory":
        await publish(env.client, {"memory": {"max_injected_memories": 0}})
    else:
        async with session_scope() as db:
            if change == "receipt":
                event = await db.get_one(WorkEvent, (wid, page["version"]))
                event.activity_id = None
            elif change == "persona":
                row = await db.get_one(WorkRow, wid)
                row.source = {**row.source, "inspiration": {**row.source["inspiration"], "persona": "former"}}
            else:
                owner = await db.scalar(select(User).where(User.subject_id == env.subject_id))
                owner.role = "member"
    if change == "role":
        assert (await env.client.get(DESK)).status_code == 403
        await get(env, wid, path, code=403)
    else:
        assert (await index(env))["pages"] == []
        await get(env, wid, path, code=404)


async def test_an_ordinary_assignment_is_never_a_personal_manuscript(logged_in):
    env = logged_in
    wid = (await post(env, dict(objective="请替我校稿")))["id"]
    assert await advance(env.settings, Model(dict(action="write", text=FIRST)))
    ref = (await get(env, wid))["latest"]
    assert (await get(env, wid, f"/artifacts/{ref}"))["body"] == FIRST
    assert (await index(env))["pages"] == []
    await get(env, wid, f"/artifacts/{ref}?current_creation=true", code=404)


@pytest.mark.parametrize("breakage", ["artifact", "verification"])
async def test_revoking_an_invitation_preserves_the_original_but_a_broken_proof_does_not(logged_in, edition, breakage):
    env = logged_in
    wid, grant = edition
    path = f"/artifacts/{grant['ref']}?current_creation=true"
    [page] = (await index(env))["pages"]
    assert page["sealed"]
    approval = await allow(env, edition)
    assert (await _revoke(env, edition, approval)).status_code == 200
    assert (await index(env))["pages"] == [page]
    state = await get(env, wid)
    assert (await get(env, wid, path)) == {"body": LAST}
    assert (await get(env, wid))["version"] == state["version"]
    async with session_scope() as db:
        if breakage == "artifact":
            event = await db.get_one(WorkEvent, (wid, page["version"]))
            event.data = {**event.data, "body": "经过修改且没有对应凭据的文字"}
        else:
            row = await db.get_one(WorkRow, wid)
            event = await db.get_one(WorkEvent, (wid, row.progress["verification"]))
            event.data = {**event.data, "ref": page["version"] - 1}
    assert (await index(env))["pages"] == []
    await get(env, wid, path, code=404)
