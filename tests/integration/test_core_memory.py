"""验证核心记忆的标签、来源、可见范围和单次上下文容量。"""

from __future__ import annotations

import pytest
from sqlalchemy import select

from ling.domains.memory.core import CoreMemoryService
from ling.infra.db import session_scope
from ling.infra.models import CoreMemoryRow, MemoryRow
from ling.kernel.context import ContextCompiler
from tests.integration.conftest import TestEnv

pytestmark = pytest.mark.w0_web


async def _window(env: TestEnv) -> str:
    return (await env.client.post("/v1/sessions", json={"title": "core"})).json()[
        "session_id"
    ]


async def _compile(env: TestEnv, window_id: str, text: str = "随便聊聊") -> str:
    async with session_scope() as session:
        compiled = await ContextCompiler(session).compile(
            subject_id=env.subject_id,
            window_id=window_id,
            user_text=text,
            current_turn_id="turn_core",
        )
    return "\n".join(m.content for m in compiled.messages)


# ------------------------------------------------------------------ 注入


async def test_core_memory_injected_every_turn(logged_in: TestEnv) -> None:
    """核心记忆必须出现在提示里，且**不依赖用户这句话是否相关**。"""
    async with session_scope() as session:
        await CoreMemoryService(session).upsert(
            subject_id=logged_in.subject_id,
            label="边界",
            text="不要主动提起他的前任",
        )
    window_id = await _window(logged_in)
    # 用户说的是完全无关的话题，核心记忆仍要在
    blob = await _compile(logged_in, window_id, "今天吃什么")
    assert "不要主动提起他的前任" in blob
    assert "边界" in blob


async def test_core_memory_is_distinct_from_recalled_history(logged_in: TestEnv) -> None:
    """核心记忆作为相处要点出现，不混成过去发生的事。"""
    async with session_scope() as session:
        await CoreMemoryService(session).upsert(
            subject_id=logged_in.subject_id, label="称呼", text="叫他阿澄"
        )
    window_id = await _window(logged_in)
    blob = await _compile(logged_in, window_id)
    assert "和对方相处时记住这些：\n- [称呼] 叫他阿澄" in blob


async def test_pin_keeps_original_scope_and_lifetime(logged_in: TestEnv) -> None:
    from ling.domains.conversation.service import ConversationService

    env = logged_in
    source_window = await _window(env)
    test_window = await _window(env)
    phrase = "称呼我为纸舟"
    async with session_scope() as session:
        source = await ConversationService(session).add_message(
            source_window, role="user", text=phrase, turn_id="turn_pin_anchor", sender_subject_id=env.subject_id,
        )
        session.add_all([
            MemoryRow(
                id="mem_pin_anchor", subject_id=env.subject_id, kind="assertion", text=phrase,
                origin="user_statement", visibility="subject_private",
                source_message_id=source.message_id, source_window_id=source_window, turn_id="turn_pin_anchor",
                source_event_ids=["turn:turn_pin_anchor"],
            ),
            MemoryRow(
                id="mem_group_pin_denied", subject_id=env.subject_id, kind="assertion", text="群内写下的安排",
                origin="user_statement", visibility="group_scope", source_visibility="group_scope",
                source_event_ids=["evt:group-pin-denied"],
            ),
        ])
        await CoreMemoryService(session).upsert(subject_id=env.subject_id, label="对照", text="保留独立边界")

    async with session_scope() as db:
        for i in range(20):
            await CoreMemoryService(db).upsert(
                subject_id=env.subject_id, label=f"p{i}", text=f"另一条{i}", priority=150,
            )
    path = "/v1/memory/mem_pin_anchor/pin"
    assert (await env.client.put("/v1/memory/mem_group_pin_denied/pin", json={"pinned": True})).status_code == 404
    assert phrase not in await _compile(env, test_window, "早上好")
    for _ in range(2):
        response = await env.client.put(path, json={"pinned": True})
        assert response.status_code == 200, response.text
    core_items = (await env.client.get("/v1/core-memory")).json()["items"]
    linked, = [item for item in core_items if item.get("source_memory_id") == "mem_pin_anchor"]
    assert linked["text"] == phrase and linked["scope"] == "private"
    assert f"[固定记忆] {phrase}" in await _compile(env, test_window, "早上好")
    assert (await env.client.put(path, json={"pinned": False})).status_code == 200
    assert phrase not in await _compile(env, test_window, "早上好")
    assert (await env.client.put(path, json={"pinned": True})).status_code == 200
    assert (await env.client.post("/v1/memory/mem_pin_anchor/forget")).status_code == 200
    prompt = await _compile(env, test_window, "早上好")
    assert phrase not in prompt and "保留独立边界" in prompt
    async with session_scope() as session:
        assert await session.scalar(select(CoreMemoryRow.id).where(
            CoreMemoryRow.source_memory_id == "mem_pin_anchor",
        )) is None


async def test_private_core_memory_hidden_in_group(logged_in: TestEnv) -> None:
    """scope=private 的核心记忆不能进群聊上下文。

    群里不该出现"他怕黑""他在吃药"这类私聊才该说的内容。
    """
    async with session_scope() as session:
        await CoreMemoryService(session).upsert(
            subject_id=logged_in.subject_id,
            label="隐私",
            text="他在吃抗抑郁药",
            scope="private",
        )
        await CoreMemoryService(session).upsert(
            subject_id=logged_in.subject_id,
            label="群规",
            text="群里不谈工作",
            scope="group",
        )
    group_window = await _window(logged_in)
    async with session_scope() as session:
        from sqlalchemy import update

        from ling.infra.models import Window

        await session.execute(
            update(Window)
            .where(Window.id == group_window)
            .values(visibility="group_scope")
        )
    blob = await _compile(logged_in, group_window)
    assert "抗抑郁药" not in blob, "私聊核心记忆泄漏到群聊"
    assert "群里不谈工作" in blob


async def test_roomy_model_keeps_core_items_past_legacy_cutoff(logged_in: TestEnv) -> None:
    async with session_scope() as session:
        core = CoreMemoryService(session)
        for index in range(8):
            await core.upsert(subject_id=logged_in.subject_id, label=f"记录{index}",
                              text="水仙" * 810 + f"第{index}件事的末尾", priority=index + 1)
    text = await _compile(logged_in, await _window(logged_in))
    assert all(f"第{index}件事的末尾" in text for index in range(8))


async def test_budget_truncates_by_priority(logged_in: TestEnv) -> None:
    """预算不够时按 priority 保留（小的先留）。"""
    async with session_scope() as session:
        await CoreMemoryService(session).upsert(
            subject_id=logged_in.subject_id, label="重要", text="这句话必须保留" * 4, priority=1
        )
        await CoreMemoryService(session).upsert(
            subject_id=logged_in.subject_id, label="次要", text="这句话应该被截掉" * 200, priority=999
        )
        blob = await CoreMemoryService(session).render(subject_id=logged_in.subject_id, budget=800)
    assert "这句话必须保留" in blob
    assert "这句话应该被截掉" not in blob


# ------------------------------------------------------------------ 写入规则


async def test_same_label_overwrites(logged_in: TestEnv) -> None:
    """同 label 覆盖而不是新增，避免"同一边界记了十条互相矛盾"。"""
    async with session_scope() as session:
        await CoreMemoryService(session).upsert(
            subject_id=logged_in.subject_id, label="边界", text="不要提工作"
        )
    async with session_scope() as session:
        await CoreMemoryService(session).upsert(
            subject_id=logged_in.subject_id, label="边界", text="不要提工作，也不要提加班"
        )
    async with session_scope() as session:
        items = await CoreMemoryService(session).list_active(logged_in.subject_id)
    assert len(items) == 1
    assert "加班" in items[0].text


async def test_stored_count_does_not_limit_additions_or_expand_group_context(logged_in: TestEnv) -> None:
    async with session_scope() as session:
        service = CoreMemoryService(session)
        for i in range(21):
            await service.upsert(subject_id=logged_in.subject_id, label=f"l{i}", text=f"私聊{i}")
        await service.upsert(subject_id=logged_in.subject_id, label="后加", text="群内可见", scope="group")
        assert len(await service.list_active(logged_in.subject_id)) == 22
        group = await service.render(subject_id=logged_in.subject_id, is_group=True, budget=20)
        assert "群内可见" in group and "私聊" not in group


async def test_empty_label_or_text_rejected(logged_in: TestEnv) -> None:
    async with session_scope() as session:
        service = CoreMemoryService(session)
        with pytest.raises(ValueError):
            await service.upsert(subject_id=logged_in.subject_id, label="", text="x")
        with pytest.raises(ValueError):
            await service.upsert(subject_id=logged_in.subject_id, label="x", text="  ")


async def test_deactivate_removes_from_context(logged_in: TestEnv) -> None:
    async with session_scope() as session:
        view = await CoreMemoryService(session).upsert(
            subject_id=logged_in.subject_id, label="临时", text="这条待会删掉"
        )
    window_id = await _window(logged_in)
    assert "这条待会删掉" in await _compile(logged_in, window_id)

    async with session_scope() as session:
        assert await CoreMemoryService(session).deactivate(
            view.core_id, logged_in.subject_id
        )
    assert "这条待会删掉" not in await _compile(logged_in, window_id)


async def test_deactivate_rejects_wrong_subject(logged_in: TestEnv) -> None:
    async with session_scope() as session:
        view = await CoreMemoryService(session).upsert(
            subject_id=logged_in.subject_id, label="x", text="y"
        )
        assert (
            await CoreMemoryService(session).deactivate(view.core_id, "subj_other")
            is False
        )


# ------------------------------------------------------------------ HTTP


async def test_api_roundtrip(logged_in: TestEnv) -> None:
    put = await logged_in.client.put(
        "/v1/core-memory",
        json={"label": "称呼", "text": "叫他阿澄", "priority": 10},
    )
    assert put.status_code == 200, put.text
    core_id = put.json()["core_id"]

    listing = await logged_in.client.get("/v1/core-memory")
    assert any(i["label"] == "称呼" for i in listing.json()["items"])

    deleted = await logged_in.client.delete(f"/v1/core-memory/{core_id}")
    assert deleted.status_code == 200


async def test_api_rejects_bad_scope(logged_in: TestEnv) -> None:
    response = await logged_in.client.put(
        "/v1/core-memory", json={"label": "x", "text": "y", "scope": "whatever"}
    )
    assert response.status_code == 422


@pytest.mark.parametrize(
    ("method", "path"),
    [("get", "/v1/core-memory"), ("put", "/v1/core-memory"),
     ("delete", "/v1/core-memory/core_x")],
)
async def test_core_memory_requires_auth(
    web_env: TestEnv, method: str, path: str
) -> None:
    handler = getattr(web_env.client, method)
    resp = await (handler(path, json={}) if method == "put" else handler(path))
    assert resp.status_code == 401


async def test_core_memory_not_injected_when_sealed(logged_in: TestEnv) -> None:
    """sealed（完全隔离）时核心记忆也不该注入。

    核心块是跨窗口常驻的，隔离时仍注入就等于"完全隔离"名不副实。
    """
    from sqlalchemy import update

    from ling.infra.models import SessionPolicyRow

    async with session_scope() as session:
        await CoreMemoryService(session).upsert(
            subject_id=logged_in.subject_id, label="常驻", text="这条不该出现在隔离窗口"
        )
        # 切到 sealed
        rows = list((await session.execute(select(SessionPolicyRow))).scalars())
        if rows:
            await session.execute(
                update(SessionPolicyRow).values(mode="sealed")
            )
        else:
            from ling.infra.models import SessionPolicyRow as P

            session.add(P(subject_id=logged_in.subject_id, mode="sealed"))
    window_id = await _window(logged_in)
    blob = await _compile(logged_in, window_id)
    assert "这条不该出现在隔离窗口" not in blob, "sealed 模式下核心记忆仍被注入"


# ---------------------------------------------------------------- traits 进上下文


async def test_persona_traits_reach_the_context(logged_in: TestEnv) -> None:
    """`traits` 必须进上下文，不只是"存着"。

    人设页有一个专门的 JSON 编辑器编辑 traits，而提示词里原本只有
    system_prompt 和 boundaries——用户在那儿写什么都无效。
    """
    from ling.domains.persona.service import PersonaService
    from ling.infra.db import session_scope
    from ling.infra.models import Persona

    async with session_scope() as session:
        # 新装**没有人格行**（2026-11-11 去掉默认人设，`ensure_default()` 现在
        # 只读不建）。这里按当前激活 id 建一行夹具，再写 traits。
        from ling.domains.persona import current as persona_current

        active_id = await persona_current.effective_persona_id(session)
        await PersonaService(session).create(
            persona_id=active_id,
            display_name="ling",
            traits={"group_chat": "群里看到感兴趣的就接一句", "tone": "偏冷"},
        )
        persona = await session.get(Persona, active_id)
        assert persona is not None

    text = await _compile(logged_in, await _window(logged_in))
    assert "group_chat" in text, f"上下文里没有 traits：{text[:300]}"
    assert "群里看到感兴趣的就接一句" in text


async def test_recall_pool_is_bounded(web_env, monkeypatch) -> None:
    """召回候选查询必须带 LIMIT。

    原来按 subject **无 LIMIT 全量取回**再在 Python 里算相关度：3 条记忆时
    没问题，几千条就是每轮扫全表——成本随记忆总量线性增长，数据少时完全
    看不出来。

    **不能断言"返回条数 ≤ N"**：召回本身还有 limit 参数，去掉 SQL LIMIT
    结果条数也不会超（第一版就这么写，负例照样绿）。所以直接抓那条 SQL，
    断言里面真有 LIMIT。
    """
    from ling.contracts.v1 import Visibility
    from ling.domains.memory import service as mem_mod
    from ling.infra.db import session_scope

    statements: list[str] = []
    async with session_scope() as session:
        svc = mem_mod.MemoryService(session)
        original = session.execute

        async def _capture(stmt, *a, **k):  # noqa: ANN001, ANN002, ANN003, ANN202
            if isinstance(stmt, object):
                text = str(stmt)
                if "memories" in text and "retracted" in text:
                    statements.append(text)
            return await original(stmt, *a, **k)

        session.execute = _capture  # type: ignore[method-assign]
        await svc.recall(
            subject_id=web_env.subject_id,
            query="任意",
            visibility_allow={Visibility.subject_private},
            limit=5,
        )

    assert statements, "没抓到召回查询"
    assert any("LIMIT" in s.upper() for s in statements), "召回查询没有上界"


async def test_oversized_entries_do_not_hide_later_whole_memories(logged_in: TestEnv) -> None:
    subject = logged_in.subject_id
    async with session_scope() as session:
        core = CoreMemoryService(session)
        for i in range(6):
            await core.upsert(subject_id=subject, label=f"长{i}", text="约定" * 15, priority=i + 1)
        await core.upsert(subject_id=subject, label="甲", text="红色围巾", priority=50)
        await core.upsert(subject_id=subject, label="乙", text="群里", scope="group", priority=60)
        assert (await core.render(subject_id=subject, budget=10)).endswith("- [甲] 红色围巾")
        assert (await core.render(subject_id=subject, budget=9)).endswith("- [乙] 群里")
        assert (await core.render(subject_id=subject, budget=10, is_group=True)).endswith("- [乙] 群里")
        assert not await core.render(subject_id=subject, budget=7)
    assert (await logged_in.client.get("/v1/core-memory")).json()["char_budget"] is None
