from dataclasses import replace
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import pytest
from fastapi.testclient import TestClient
from sqlalchemy.ext.asyncio import AsyncSession

from ling.api import deps
from ling.api.routes import living_soul
from ling.app import create_app
from ling.config import Settings
from ling.domains.awareness.service import IsolationMode
from ling.domains.memory import purge
from ling.domains.persona.living_state import (
    LIVING_STATE_FILENAME,
    LivingPersonaState,
    LivingStateStore,
)
from ling.domains.proactive.unsent_drafts import (
    UNSENT_DRAFTS_FILENAME,
    UnsentDraft,
    UnsentDraftStore,
)
from ling.domains.relationship.strata import (
    STRATA_FILENAME,
    RelationshipMilestone,
    SharedSymbol,
    StrataStore,
)
from ling.domains.world.open_loops import OPEN_LOOPS_FILENAME, OpenLoop, OpenLoopStore
from ling.infra.models import RelationshipEvent
from ling.kernel import env_facts
from ling.kernel.audience import AudienceSnapshot
from ling.kernel.context import ContextCompiler
from ling.ports.channel import GroupHistoryAccess

SUBJECT = "subject_a"
OTHER = "subject_b"
OWNER = "subject_owner"
ACTOR = "actor_test"


@pytest.fixture
def now():
    # A long run can spend more than the entire lifetime of a draft in collection and earlier tests.
    return datetime.now(UTC)


@pytest.fixture
def expires(now):
    return now + timedelta(hours=2)


@pytest.fixture
def stores(tmp_path, now, expires):
    loops = OpenLoopStore(tmp_path / OPEN_LOOPS_FILENAME)
    loops.add_loop(OpenLoop("private-loop", "user", SUBJECT, "subject_private", "私聊线头", "", None, expires))
    loops.add_loop(OpenLoop("other-loop", "user", OTHER, "subject_private", "别人的线头", "", None, expires))
    loops.add_loop(OpenLoop("actor-loop", "actor", None, "actor_private", "水彩练习", "", None, expires))
    strata = StrataStore(tmp_path / STRATA_FILENAME)
    symbol = SharedSymbol("private-symbol", SUBJECT, "subject_private", "私聊暗梗", "解释", 2, None, ["private"])
    strata.upsert_symbol(symbol)
    strata.upsert_symbol(replace(symbol, symbol_id="inactive", hit_count=1))
    strata.upsert_symbol(replace(symbol, subject_id=OTHER, phrase="别人的暗梗"))
    strata.upsert_milestone(RelationshipMilestone(
        "private-milestone", SUBJECT, "2026-10-10", "私聊里程碑", "回忆", "subject_private", ["private"],
    ))
    living = LivingStateStore(tmp_path / LIVING_STATE_FILENAME)
    living.save(LivingPersonaState(ACTOR, mood_label="专注", social_battery=0.2))
    drafts = UnsentDraftStore(tmp_path / UNSENT_DRAFTS_FILENAME)
    draft = UnsentDraft("draft", SUBJECT, "还顺利吗？", "dnd", now, expires)
    drafts.add_draft(draft, now=now)
    drafts.add_draft(replace(draft, subject_id=OTHER, text="别人的草稿"), now=now)
    return SimpleNamespace(loops=loops, strata=strata, drafts=drafts)


@pytest.fixture
def api(tmp_path, monkeypatch):
    # 使用真实 app 注册、鉴权依赖与 Pydantic 路径，替换数据库与账号查询。
    app = create_app(Settings(data_dir=tmp_path, actor_id=ACTOR))
    result = Mock()
    result.one.return_value = (8, 16)
    session = SimpleNamespace(execute=AsyncMock(return_value=result))
    app.dependency_overrides[deps.get_session] = lambda: session
    users = {
        token: SimpleNamespace(subject_id=subject, role=role, must_change_password=False)
        for token, subject, role in (("member", SUBJECT, "user"), ("other", OTHER, "user"), ("owner", OWNER, "owner"))
    }
    monkeypatch.setattr(deps.IdentityService, "resolve_token", AsyncMock(side_effect=users.get))
    purging = set()

    async def has_open_purge(db, *, subject_id):
        assert db is session
        return subject_id in purging

    monkeypatch.setattr(living_soul, "has_open_purge", has_open_purge)
    return TestClient(app), purging


def bearer(token):
    return {"Authorization": f"Bearer {token}"}


def test_ls_c7_reads_are_mounted_authenticated_and_fail_closed(api, stores, now):
    client, purging = api
    member = bearer("member")
    empty = {"open-loops": {"loops": []}, "strata": {"stance": "new", "shared_symbols": [], "milestones": []},
             "state": None, "unsent-drafts": {"drafts": []}}
    visible = {}
    for resource in empty:
        path = f"/v1/living/{resource}"
        assert client.get(path).status_code == 401
        response = client.get(path, headers=member)
        assert response.status_code == 200
        visible[resource] = response.json()
    assert {loop["loop_id"] for loop in visible["open-loops"]["loops"]} == {"private-loop", "actor-loop"}
    strata = visible["strata"]
    assert strata["stance"] == "close"
    assert [item["symbol_id"] for item in strata["shared_symbols"]] == ["private-symbol"]
    assert "source_event_ids" not in strata["shared_symbols"][0]
    assert [item["milestone_id"] for item in strata["milestones"]] == ["private-milestone"]
    assert visible["state"]["actor_id"] == ACTOR
    assert visible["state"]["mood_label"] == "专注"
    assert [item["text"] for item in visible["unsent-drafts"]["drafts"]] == ["还顺利吗？"]
    assert visible["unsent-drafts"]["drafts"][0]["mentioned"] is False
    assert client.get("/v1/living/unsent-drafts", headers=member).json() == visible["unsent-drafts"]

    purging.add(SUBJECT)
    for resource, expected in empty.items():
        response = client.get(f"/v1/living/{resource}", headers=member)
        assert response.status_code == 200
        assert response.json() == expected
    assert stores.drafts.list_drafts(subject_id=SUBJECT)[0].mentioned is False
    assert client.get("/v1/living/unsent-drafts", headers=bearer("other")).json()["drafts"][0]["text"] == "别人的草稿"
    purging.clear()
    assert stores.drafts.consume(subject_id=SUBJECT, now=now).selected_for_prompt is True
    used = client.get("/v1/living/unsent-drafts", headers=member).json()["drafts"][0]
    assert used["selected_for_prompt"] is True and used["mentioned"] is False


def test_ls_c7_owner_create_and_patch_reject_unknown_fields(api, now, expires):
    loop_body = {"title": "下周面试", "expires_at": expires.isoformat()}
    obsession_body = {
        "topic": "胶片摄影", "started_at": now.isoformat(), "expires_at": expires.isoformat(), "enthusiasm": 0.8,
    }
    client, _ = api
    owner = bearer("owner")
    member = bearer("member")
    loops_path = "/v1/living/open-loops"
    state_path = "/v1/living/state"
    assert client.post(loops_path, headers=member, json=loop_body).status_code == 403
    assert client.post(loops_path, headers=owner, json={**loop_body, "state": "resolved"}).status_code == 422
    created = client.post(loops_path, headers=owner, json=loop_body)
    assert created.status_code == 201
    assert created.json()["subject_id"] == OWNER
    assert created.json()["state"] == "open"
    assert client.get(loops_path, headers=owner).json()["loops"] == [created.json()]

    patch = {"social_battery": 0.25, "current_obsessions": [obsession_body]}
    assert client.patch(state_path, headers=member, json=patch).status_code == 403
    assert client.patch(state_path, headers=owner, json={**patch, "actor_id": "spoof"}).status_code == 422
    nested_extra = {"current_obsessions": [{**obsession_body, "extra": True}]}
    assert client.patch(state_path, headers=owner, json=nested_extra).status_code == 422
    updated = client.patch(state_path, headers=owner, json=patch)
    assert updated.status_code == 200
    assert updated.json()["social_battery"] == 0.25
    assert updated.json()["current_obsessions"][0]["topic"] == "胶片摄影"
    assert client.patch(state_path, headers=owner, json={"mood_label": "专注"}).json()["social_battery"] == 0.25


def test_ls_c7_resolve_requires_subject_or_owner_and_respects_target_purge(api, stores):
    client, purging = api
    path = "/v1/living/open-loops/{}/resolve"
    note = {"outcome_note": "已处理"}
    member = bearer("member")
    owner = bearer("owner")
    assert client.post(path.format("private-loop"), headers=member, json={**note, "subject_id": OTHER}).status_code == 422
    assert client.post(path.format("other-loop"), headers=member, json=note).status_code == 404
    assert client.post(path.format("actor-loop"), headers=member, json=note).status_code == 404
    own = client.post(path.format("private-loop"), headers=member, json=note)
    assert own.status_code == 200 and own.json()["state"] == "resolved"
    purging.add(OTHER)
    assert client.post(path.format("other-loop"), headers=owner, json=note).status_code == 404
    loop = next(item for item in stores.loops.list_loops() if item.loop_id == "other-loop")
    assert loop.state == "open"
    purging.clear()
    allowed = client.post(path.format("other-loop"), headers=owner, json=note)
    assert allowed.status_code == 200 and allowed.json()["state"] == "resolved"
    loop = next(item for item in stores.loops.list_loops() if item.loop_id == "other-loop")
    assert loop.outcome_note == "已处理"


@pytest.fixture
def compile_context(tmp_path, monkeypatch, now):
    monkeypatch.setattr(env_facts, "_utcnow", lambda: now)

    async def run(*, is_group=False, sealed=False, purging=False, purge_error=False, data_dir=tmp_path):
        visibility = "group_scope" if is_group else "subject_private"
        snapshot = AudienceSnapshot(
            SUBJECT, "window", visibility, IsolationMode.sealed if sealed else IsolationMode.continuous, 1, False,
            frozen_at=now,
        )
        session = AsyncMock(spec=AsyncSession)
        session.get.return_value = None
        result = Mock()
        result.one.return_value = (8, 16)

        async def execute(stmt):
            if hasattr(stmt, "get_final_froms") and stmt.get_final_froms() == [RelationshipEvent.__table__]:
                return result
            raise RuntimeError("unrelated DB access")

        session.execute.side_effect = execute
        # This fixture has no published persona or settings database.
        compiler = ContextCompiler(
            session, actor_id=ACTOR, data_dir=data_dir, persona_id="",
            group_history=GroupHistoryAccess("window", frozenset({"group-message"})),
        )
        compiler._persona.get_or_none = AsyncMock(return_value=None)
        compiler._conversation.get_window_for_turn = AsyncMock(
            return_value=SimpleNamespace(visibility=visibility, channel="web")
        )
        compiler._conversation.read_window_context = AsyncMock(return_value=None)
        compiler._conversation.messages_for_prompt = AsyncMock(return_value=[])
        compiler._has_replyable_ids = AsyncMock(return_value=False)
        async def freeze(_session, *, whole_group_source_ids, **kwargs):
            assert whole_group_source_ids == frozenset({"group-message"})
            return replace(snapshot, whole_group_source_ids=whole_group_source_ids if is_group else frozenset())

        monkeypatch.setattr(AudienceSnapshot, "freeze", freeze)
        monkeypatch.setattr(purge, "has_open_purge", AsyncMock(
            return_value=purging, side_effect=RuntimeError("purge status unavailable") if purge_error else None,
        ))
        return await compiler.compile(
            subject_id=SUBJECT, window_id="window", user_text="hi", is_group=is_group,
            current_turn_id="test-turn",
        )

    return run


def prompt(compiled):
    return "\n".join(message.content for message in compiled.messages)


@pytest.mark.asyncio
async def test_context_real_compile_wires_all_four_sources_and_respects_hard_gates(
    compile_context, stores, tmp_path, now,
):
    markers = ("私聊线头", "水彩练习", "私聊暗梗", "私聊里程碑", "社交电量偏低（来源不明）", "还顺利吗？")
    absent = await compile_context(data_dir=tmp_path / "empty")
    for kwargs in ({"purging": True}, {"sealed": True}, {"purge_error": True}):
        gated = await compile_context(**kwargs)
        assert all(marker not in prompt(gated) for marker in markers)
        assert stores.drafts.list_drafts(subject_id=SUBJECT, now=now)
    assert prompt(await compile_context(purging=True)) == prompt(absent)
    active = await compile_context()
    assert all(marker in prompt(active) for marker in markers)
    assert all("别人的" not in item.text for item in active.contributions)
    second = prompt(await compile_context())
    assert "还顺利吗？" not in second and "私聊暗梗" not in second
    assert "私聊线头" in second and "hi" in second


@pytest.mark.asyncio
async def test_context_group_source_is_checked_before_ranking_and_draft_stays_private(
    compile_context, stores, now, expires,
):
    own = SharedSymbol("known", SUBJECT, "group_scope", "本群暗梗", "解释", 2, None, ["message:group-message"])
    stores.strata.upsert_symbol(own)
    stores.strata.upsert_symbol(replace(own, symbol_id="foreign", phrase="外群暗梗", hit_count=99, source_event_ids=["other-group"]))
    stores.strata.upsert_symbol(replace(own, symbol_id="unknown", phrase="未知来源暗梗", hit_count=99, source_event_ids=[]))
    stores.loops.add_loop(OpenLoop(
        "group-loop", "user", SUBJECT, "group_scope", "本群线头", "", None, expires,
        source_event_ids=["group-message"],
    ))
    result = prompt(await compile_context(is_group=True))
    assert "本群暗梗" in result and "本群线头" in result and "水彩练习" in result
    for marker in ("外群暗梗", "未知来源暗梗", "私聊线头", "私聊暗梗", "私聊里程碑", "还顺利吗？"):
        assert marker not in result
    assert stores.drafts.list_drafts(subject_id=SUBJECT, now=now)


@pytest.mark.asyncio
async def test_context_continues_when_an_optional_store_is_corrupt(compile_context, stores):
    stores.strata.path.write_text("{bad json", encoding="utf-8")
    context = prompt(await compile_context())
    assert "hi" in context and "私聊线头" in context and "社交电量偏低（来源不明）" in context and "还顺利吗？" in context


def test_self_canon_read_is_authenticated_scoped_and_fail_closed(api, tmp_path, now):
    """她说过的关于自己的话：只读视图与提示词同一份台账、同一套可见性。

    判据：未登录 401；本人看到公开条目与**自己**私聊里的条目，看不到别人私聊里的、
    已被取代的、已过期的；主体有未完成清除时为空。别人登录看到的是另一组——
    这一条区分"按主体过滤"与"全量返回"两种实现。
    """
    from ling.domains.persona.self_canon import SELF_CANON_FILENAME, SelfCanonEntry, SelfCanonStore

    store = SelfCanonStore(tmp_path / SELF_CANON_FILENAME)

    def entry(entry_id, statement, *, visibility="actor_public", subject_id=None, **extra):
        return SelfCanonEntry(
            entry_id=entry_id, actor_id=ACTOR, category="meal", statement=statement, source="reply",
            visibility=visibility, subject_id=subject_id, created_at=now, **extra,
        )

    for item in (
        entry("public", "昨天吃了拉面"),
        entry("mine", "周末想去看展", visibility="subject_private", subject_id=SUBJECT),
        entry("theirs", "最近在学吉他", visibility="subject_private", subject_id=OTHER),
        entry("old", "以前不吃辣", superseded=True),
        entry("expired", "今早喝了咖啡", expires_at=now - timedelta(minutes=1)),
    ):
        store.add_entry(item)

    client, purging = api
    assert client.get("/v1/living/self-canon").status_code == 401
    mine = client.get("/v1/living/self-canon", headers=bearer("member")).json()["entries"]
    assert {item["entry_id"] for item in mine} == {"public", "mine"}
    assert "actor_id" not in mine[0] and "subject_id" not in mine[0]
    theirs = client.get("/v1/living/self-canon", headers=bearer("other")).json()["entries"]
    assert {item["entry_id"] for item in theirs} == {"public", "theirs"}

    purging.add(SUBJECT)
    assert client.get("/v1/living/self-canon", headers=bearer("member")).json() == {"entries": []}
