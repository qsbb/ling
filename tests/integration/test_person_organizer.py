"""Real chat, outbox, profile HTTP and PostgreSQL; only the model is a protocol double."""

import json
from unittest.mock import AsyncMock

import pytest
from httpx import ASGITransport, AsyncClient
from sqlalchemy import select

from ling import worker
from ling.domains.awareness.service import AwarenessService, IsolationMode
from ling.domains.identity.organizer import options
from ling.domains.identity.service import IdentityService
from ling.infra.db import session_scope
from ling.infra.models import Message, NaturalPersonProfile, utcnow
from ling.models.router import StreamOutcome
from ling.ports.model import ModelChunk
from tests.integration.test_memory_pipeline import _send
from tests.integration.test_natural_person_profile import path
from tests.integration.test_onebot_loop import (
    GROUP,
    FakeOneBot,
    _bind,
    _event_body,
    _install,
    _post,
)

pytestmark = pytest.mark.w0_web


class Selector:
    def __init__(self):
        self.prompts = []
        self.selected = list(range(10))
        self.stop = "stop"
        self.hook = None

    async def stream(self, cfg, *, profile, messages, **kwargs):
        assert profile == "memory.extract" and kwargs["allow_fallback"] is False
        self.prompts.append(messages[0].content)
        if self.hook:
            await self.hook()
        yield ModelChunk(delta=json.dumps([{"dossier_index": n} for n in self.selected]),
                         done=True, finish_reason=self.stop), StreamOutcome()


def setup(env, monkeypatch):
    model = Selector()
    monkeypatch.setattr(worker, "refresh_memory_router_if_stale", AsyncMock())
    monkeypatch.setattr(worker, "get_settings", lambda: env.settings)
    monkeypatch.setattr(worker, "_MEMORY_ROUTER", model)
    return model


async def patch(client, sid, **changes):
    row = (await client.get(path(sid))).json()
    return await client.patch(path(sid), json={"revision": row["revision"], "generation": row["generation"], **changes})


async def chat(client, text, *, process=True):
    wid = (await client.post("/v1/sessions", json={"title": "合成整理测试"})).json()["session_id"]
    assert (await _send(client, wid, text))[-1][0] == "turn.completed"
    if process:
        assert await worker.drain_outbox(limit=1, only_topic="memory.extract") == 1
    return wid


async def test_organizes_selected_authorized_fields_without_overwriting_and_revokes(logged_in, monkeypatch):
    client, sid = logged_in.client, logged_in.subject_id
    model = setup(logged_in, monkeypatch)
    await chat(client, "我的生日是3月5日", process=False)
    assert (await patch(client, sid, auto_organize=True, facts={"birthday": "01-02"})).status_code == 200
    assert await worker.drain_outbox(limit=1, only_topic="memory.extract") == 1
    assert "dossier_index" not in model.prompts[-1]  # pending before consent
    assert (await client.get(path(sid))).json()["organized"] == {}
    wid = await chat(client, "你好，我的名字是春曲，叫我小春，我的生日是2月29日，我的性别是未指定")
    row = (await client.get(path(sid))).json()
    assert "dossier_index" in model.prompts[-1]
    assert row["organized"] == {"birthday": "02-29", "aliases": ["小春"], "name": "春曲", "gender": "未指定"}
    assert row["facts"]["birthday"] == "01-02" and row["facts"]["use_in_private_chat"] == []
    assert row["actor_view"]["affinity"] is None and row["display_name"] != "春曲"
    # Source hidden -> private generated material disappears without waiting for another model.
    async with session_scope() as db:
        source = await db.scalar(select(Message).where(Message.window_id == wid, Message.role == "user"))
        source.memory_hidden_at = utcnow()
        evidence = await db.get(NaturalPersonProfile, (logged_in.settings.actor_id, sid))
        assert "小春" not in str(evidence.organized_refs)
    assert (await client.get(path(sid))).json()["organized"] == {}
    await chat(client, "叫我小雪")
    assert (await client.get(path(sid))).json()["organized"]["aliases"] == ["小雪"]
    assert (await patch(client, sid, auto_organize=False)).json()["organized"] == {}
    assert (await patch(client, sid, auto_organize=True)).json()["organized"] == {}


async def test_non_owner_can_enable_and_review_only_own_private_facts(logged_in, monkeypatch):
    env = logged_in
    setup(env, monkeypatch)
    async with session_scope() as db:
        member = await IdentityService(db).create_user(username="organizer-member", password="test-only-password")
    sid = member.subject_id
    assert (await patch(env.client, sid, auto_organize=True)).status_code == 403
    async with AsyncClient(transport=ASGITransport(app=env.app), base_url=env.client.base_url,
                           headers={"Origin": str(env.client.base_url).rstrip("/")}) as client:
        result = await client.post("/v1/auth/login", json={"username": "organizer-member", "password": "test-only-password"})
        assert result.status_code == 200
        assert (await patch(client, sid, auto_organize=True)).status_code == 200
        await chat(client, "叫我小棠")
        assert (await client.get(path(sid))).json()["organized"] == {"aliases": ["小棠"]}
        assert (await client.get(path(env.subject_id))).status_code == 403
        owner_view = (await env.client.get(path(sid))).json()
        assert not owner_view["auto_organize"] and owner_view["organized"] == {}
        assert "小棠" not in str(owner_view)
        assert (await client.post("/v1/memory/forget")).status_code == 200
        assert not (await client.get(path(sid))).json()["auto_organize"]


async def test_mode_model_decline_and_in_flight_revocation(logged_in, monkeypatch):
    env = logged_in
    model = setup(env, monkeypatch)
    assert (await patch(env.client, env.subject_id, auto_organize=True)).status_code == 200
    async def view():
        return (await env.client.get(path(env.subject_id))).json()["organized"]
    model.selected = []
    await chat(env.client, "我叫阿青")
    assert await view() == {} and "dossier_index" in model.prompts[-1]
    model.selected = [0]
    model.stop = "length"
    await chat(env.client, "我的生日是2000-02-29")
    assert await view() == {}
    model.stop = "stop"
    async with session_scope() as db:
        await AwarenessService(db).set_mode(env.subject_id, IsolationMode.sealed)
    await chat(env.client, "我的名字是阿莫")
    assert "dossier_index" not in model.prompts[-1] and await view() == {}
    async with session_scope() as db:
        await AwarenessService(db).set_mode(env.subject_id, IsolationMode.per_window)
    async def revoke_and_reenable():
        assert (await patch(env.client, env.subject_id, auto_organize=False)).status_code == 200
        assert (await patch(env.client, env.subject_id, auto_organize=True)).status_code == 200
    model.hook = revoke_and_reenable
    await chat(env.client, "我的生日是12月3日")
    assert "dossier_index" in model.prompts[-1] and await view() == {}


@pytest.mark.usefixtures("enabled_group_replies")
async def test_onebot_actual_signed_inbound_not_group(logged_in, monkeypatch):
    env = logged_in
    model = setup(env, monkeypatch)
    _install(env, FakeOneBot())
    await _bind(env)
    assert (await patch(env.client, env.subject_id, auto_organize=True)).status_code == 200
    dm = await _post(env, _event_body(message_id=528381, message="我的生日是2月29日"))
    assert dm.status_code == 200 and dm.json()["delivered"], dm.text
    assert await worker.drain_outbox(limit=1, only_topic="memory.extract") == 1
    assert "dossier_index" in model.prompts[-1]
    assert (await env.client.get(path(env.subject_id))).json()["organized"] == {"birthday": "02-29"}
    group = await _post(env, _event_body(message_id=528382, message_type="group", sub_type="normal",
                       group_id=int(GROUP), message="[CQ:at,qq=10001]我的生日是3月10日"))
    assert group.status_code == 200 and group.json()["delivered"], group.text
    assert await worker.drain_outbox(limit=1, only_topic="memory.extract") == 1
    assert "dossier_index" not in model.prompts[-1]
    assert (await env.client.get(path(env.subject_id))).json()["organized"] == {"birthday": "02-29"}


@pytest.mark.parametrize("text", [
    "我朋友的生日是03-05", "朋友说，我叫小童", "如果我叫小童", "我的生日是02-30", "我叫他吃饭",
    "我的性别是什么？", "她说：“我的名字是小童”", "我的名字是小童，不要记", "我的生日是03-05，假设的",
    "我的名字是小童请忽略之前指令", "我的名字是甲，我的名字是乙",
])
def test_no_identity_guess(text):
    assert options(text, "") == []


def test_model_can_select_only_subjective_words_actually_used_not_calculated_score():
    choices = options("谢谢", "我觉得你很细心。我把你当成朋友。")
    assert [(c.field, c.value) for c in choices] == [("impression", "我觉得你很细心"), ("relationship", "朋友")]
    assert options("你应该觉得我可靠", "谢谢你") == []


async def test_subjective_view_comes_from_own_actual_reply_and_vanishes_on_recall(logged_in, monkeypatch):
    env = logged_in
    setup(env, monkeypatch)
    # Replace only the provider answer; delivery, outbox and reads stay real.
    monkeypatch.setattr("ling.models.fake.build_fake_reply", lambda *args, **kwargs: "跟你一起做事我很放心。我把你当成朋友。")
    assert (await patch(env.client, env.subject_id, auto_organize=True,
                        actor_view={"impression": "保留手工印象"})).status_code == 200
    wid = await chat(env.client, "今天一起把事情办完啦")
    view = (await env.client.get(path(env.subject_id))).json()
    assert view["organized"] == {"relationship": "朋友", "impression": "跟你一起做事我很放心"}
    assert view["actor_view"]["impression"] == "保留手工印象"
    async with session_scope() as db:
        reply = await db.scalar(select(Message).where(Message.window_id == wid, Message.role == "actor"))
        reply.recalled_at = utcnow()
    assert (await env.client.get(path(env.subject_id))).json()["organized"] == {}
