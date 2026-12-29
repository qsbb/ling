"""Real HTTP, PostgreSQL and normal reply projection. No production data or model."""
import json

import pytest
from httpx import ASGITransport, AsyncClient

from ling.domains.awareness.service import AwarenessService, IsolationMode
from ling.domains.identity.service import IdentityService
from ling.infra.db import session_scope
from ling.infra.models import NaturalPersonProfile
from tests.integration.test_memory_pipeline import _send
from tests.integration.test_onebot_loop import (
    GROUP,
    FakeOneBot,
    _bind,
    _event_body,
    _install,
    _post,
)

pytestmark = pytest.mark.w0_web
LABEL = "别名_柠檬海_314"
NOTE = "秘密的关系备注_101"


def path(subject):
    return f"/v1/accounts/subjects/{subject}/profile"


async def update(client, subject, *, facts=None, actor_view=None):
    current = (await client.get(path(subject))).json()
    return await client.patch(path(subject), json={
        "revision": current["revision"], "generation": current["generation"],
        **({"facts": facts} if facts is not None else {}),
        **({"actor_view": actor_view} if actor_view is not None else {}),
    })


async def test_profile_keeps_self_facts_private_and_owner_notes_separate(logged_in):
    env = logged_in
    client = env.client
    async with session_scope() as s:
        guest = await IdentityService(s).create_user(username="profile-member", password="only-for-test-password")
    sid = guest.subject_id
    initial = await client.get(path(sid))
    assert initial.status_code == 200 and initial.headers["cache-control"] == "no-store"
    assert initial.json()["revision"] == 0
    updated = await update(client, sid,
        facts={"birthday": "02-29", "gender": "不预设", "aliases": [LABEL, LABEL]},
        actor_view={"relationship": "项目同伴", "impression": NOTE, "affinity": -30},
    )
    assert updated.status_code == 200, updated.text
    assert updated.json()["facts_source"] == "owner_note"
    assert updated.json()["facts"]["aliases"] == [LABEL]
    assert updated.json()["actor_view"]["affinity"] == -30
    assert (await client.patch(path(sid), json={
        "revision": 0, "generation": 0, "facts": {"birthday": "12-01"},
    })).status_code == 409
    bad_origin = await client.patch(path(sid), headers={"Origin": "https://outside.invalid"}, json={
        "revision": 1, "generation": 0, "facts": {"birthday": "12-01"},
    })
    assert bad_origin.status_code == 403
    assert (await update(client, sid, facts={
        "birthday": "04-01", "use_in_private_chat": ["birthday"],
    })).status_code == 403
    async with AsyncClient(transport=ASGITransport(app=env.app), base_url=client.base_url,
                           headers={"Origin": str(client.base_url).rstrip("/")}) as member:
        login = await member.post("/v1/auth/login", json={
            "username": "profile-member", "password": "only-for-test-password",
        })
        assert login.status_code == 200, login.text
        assert (await member.get(path(env.subject_id))).status_code == 403
        visible = (await member.get(path(sid))).json()
        assert visible["actor_view"] is None and visible["facts"]["aliases"] == []
        assert visible["observed"] is None and visible["facts_source"] is None
        assert NOTE not in str(visible) and LABEL not in str(visible)
        assert (await update(member, sid, actor_view={"affinity": 1})).status_code == 403
        own = await update(member, sid, facts={"birthday": "02-29", "aliases": ["本人别名"],
                                             "gender": "本人自定", "use_in_private_chat": ["birthday"]})
        assert own.status_code == 200, own.text
        assert own.json()["facts_source"] == "self"
        view = (await client.get(path(sid))).json()
        assert view["facts_editable"] is False and view["facts"]["birthday"] is None
        assert view["actor_view"]["impression"] == NOTE
        assert (await update(client, sid, facts={"gender": "覆盖"})).status_code == 403
        after = await member.post("/v1/memory/forget")
        assert after.status_code == 200, after.text
        assert (await member.get(path(sid))).json()["facts"]["birthday"] is None
        assert (await member.patch(path(sid), json={"revision": 0, "generation": 0,
                                                   "facts": {"birthday": "02-29"}})).status_code == 409
    async with session_scope() as s:
        assert await s.get(NaturalPersonProfile, (env.settings.actor_id, sid)) is None


@pytest.mark.parametrize("birthday", ["2023-02-29", "02-30", "2099-05-01", "0000-01-01", "2001", "3-5"])
async def test_invalid_or_impossible_birthdays_are_rejected(logged_in, birthday):
    assert (await update(logged_in.client, logged_in.subject_id,
                         facts={"birthday": birthday})).status_code == 422


@pytest.mark.usefixtures("enabled_group_replies")
async def test_authorized_profile_only_reaches_same_private_chat_when_relevant(logged_in, monkeypatch):
    env = logged_in
    client, sid = env.client, env.subject_id
    messages = []
    original = env.app.state.router.stream

    async def capture(config, *, profile, messages: list, **kwargs):
        # Record model messages on actual path; delegate to local Fake provider.
        contexts.append(json.dumps([m.content for m in messages], ensure_ascii=False, default=str))
        async for item in original(config, profile=profile, messages=messages, **kwargs):
            yield item

    contexts = messages
    monkeypatch.setattr(env.app.state.router, "stream", capture)
    person = await client.post("/v1/personas", json={"display_name": "合成角色", "system_prompt": "聊些日常。"})
    assert person.status_code == 201
    await client.post(f"/v1/personas/{person.json()['persona_id']}/activate")

    async def web(text):
        contexts.clear()
        res = await client.post("/v1/sessions", json={"title": "隔离测试"})
        await _send(client, res.json()["session_id"], text)
        assert contexts
        return "\n".join(contexts)

    assert (await update(client, sid, facts={"birthday": "02-29", "aliases": [LABEL], "gender": "合成性别_771"},
                         actor_view={"impression": NOTE, "affinity": 35})).status_code == 200
    assert LABEL not in await web("我有一个昵称是什么？")
    assert (await update(client, sid, facts={"birthday": "02-29", "aliases": [LABEL],
       "gender": "合成性别_771", "use_in_private_chat": ["birthday", "aliases"]})).status_code == 200
    triggered = await web("我资料里写的昵称和生日是什么？")
    assert LABEL in triggered and "02-29" in triggered and '"2000-02-29"' not in triggered
    assert NOTE not in triggered and "合成性别_771" not in triggered
    assert LABEL not in await web("今天这一顿饭还不错")
    assert LABEL not in await web("你知道小鹤的生日和昵称吗？")
    for text in ("我生日几号？", "对了，我是哪天出生的呀？"):
        assert "02-29" in await web(text)
    for text in ("我的同事生日是哪天？", "我的朋友的生日和昵称是什么？", "我有一个同事，知道她的生日吗？"):
        other = await web(text)
        assert "02-29" not in other and LABEL not in other
    mixed = await web("我的昵称和同事的生日是什么？")
    assert LABEL in mixed and "02-29" not in mixed

    fake = FakeOneBot()
    _install(env, fake)
    await _bind(env)
    contexts.clear()
    dm = await _post(env, _event_body(message_id=28081, message="还记得我的昵称吗？"))
    assert dm.status_code == 200 and dm.json()["delivered"], dm.text
    assert LABEL in "\n".join(contexts) and NOTE not in "\n".join(contexts)
    contexts.clear()
    group = await _post(env, _event_body(message_id=28082, message_type="group", sub_type="normal",
                                        group_id=int(GROUP), message="[CQ:at,qq=10001]还记得我的昵称吗？"))
    assert group.status_code == 200 and group.json()["delivered"], group.text
    assert contexts and LABEL not in "\n".join(contexts)
    async with session_scope() as s:
        await AwarenessService(s).set_mode(sid, IsolationMode.sealed)
    assert LABEL not in await web("我的昵称是什么？")
    async with session_scope() as s:
        await AwarenessService(s).set_mode(sid, IsolationMode.per_window)
    assert (await update(client, sid, facts={"aliases": [LABEL], "use_in_private_chat": []})).status_code == 200
    assert LABEL not in await web("我的昵称是什么？")


async def test_same_alias_and_even_manual_identity_merge_never_copy_profiles(logged_in):
    env = logged_in
    async with session_scope() as s:
        one = await IdentityService(s).create_user(username="same-alias-a", password="only-for-test-password")
        two = await IdentityService(s).create_user(username="same-alias-b", password="only-for-test-password")
    a, b = one.subject_id, two.subject_id
    assert (await update(env.client, a, facts={"birthday": "09-01", "aliases": ["同名"]})).status_code == 200
    assert (await update(env.client, b, facts={"birthday": "07-02", "aliases": ["同名"]})).status_code == 200
    before = await env.client.get("/v1/accounts/subjects")
    assert before.status_code == 200
    async with session_scope() as s:
        assert await IdentityService(s).resolve_account("onebot-test", "同名") is None
    merged = await env.client.post("/v1/accounts/subjects/merge", json={"source_id": a, "target_id": b})
    assert merged.status_code == 200, merged.text
    assert (await env.client.get(path(a))).status_code == 409
    assert (await env.client.get(path(b))).json()["facts"]["birthday"] == "07-02"
    detached = await env.client.post(f"/v1/accounts/subjects/{a}/unmerge", json={})
    assert detached.status_code == 200, detached.text
    assert (await env.client.get(path(a))).json()["facts"]["birthday"] == "09-01"
    assert (await env.client.get(path(b))).json()["facts"]["birthday"] == "07-02"
