"""⑤ 对话与主动性 的设置面：门槛从设置写进决策与主动服务。

两组参数分别对应「要不要接话」和「要不要主动找你」：

- `group_turn_budget`：群聊里角色近期已发言几次就不再插话
- `proactive_daily_limit` / `quiet_*_minute`：每天最多主动几次、什么时段闭嘴

默认值 = 原常量，不配置时行为完全不变。
"""

from __future__ import annotations

import asyncio
from datetime import UTC, datetime

import pytest

from ling.api.routes.chat import _group_turn_budget
from ling.domains.proactive.service import ProactivityService
from ling.infra.db import session_scope
from ling.kernel.decision import DecisionContext, DecisionEngine
from ling.ports.config import DialoguePolicy
from ling.settings.service import _dialogue_policy
from tests.integration.conftest import TestEnv

pytestmark = pytest.mark.w0_web

ACTOR = "actor_ling"

DEFAULTS = {
    "direct_inbound_debug": False,
    "group_turn_budget": "unlimited",
    "proactive_daily_limit": 2,
    # 免打扰默认关闭（起点==终点恒不成立），见 ports/config.py 的说明
    "quiet_start_minute": 0,
    "quiet_end_minute": 0,
    # 自主度：私聊可沉默（用户明确要求），群里被 @ 可沉默
    "private_reply_preference": "",
    "private_may_stay_silent": True,
    "group_mention_requires_reply": False,
    # 休息时可以先不进入决策（"没空回"）
    "rest_may_skip": True,
    "group_attention_deferred": True,
    "inbound_merge_enabled": True,
    "reply_when_available": True,
    "proactive_delivery_enabled": True,
    # 仅向有权限的渠道投递
    "group_reply_delivery_enabled": True,
    "tools_enabled": True,
    "browser_search_enabled": True,
    "bilibili_search_enabled": True,
    # 说话倾向默认 natural（§17.4）：不配置时行为与"她现在这样"最接近，
    # 也不会把她突然变成"每句都发语音"。
    "voice_preference": "",
    "voice_willingness": "natural",
    "call_voices": {},
    # 音色默认**全空**：没有 kind 就没有音色，`_voice_for_tts` 据此降级发文字。
    # 这几个 None 不是"忘了填"，是"没配语音"的唯一表达方式。
    "voice": {
        "kind": None,
        "voice_id": None,
        "reference_asset_id": None,
        "speed": 1.0,
        "vol": 1.0,
        "pitch": 0,
        "emotion": None,
    },
}


async def _publish(env: TestEnv, payload: dict) -> dict:
    draft = await env.client.put("/v1/settings/draft", json=payload)
    assert draft.status_code == 200, draft.text
    revision = draft.json()["revision"]
    published = await env.client.post("/v1/settings/publish", json={"revision": revision})
    assert published.status_code == 200, published.text
    return (await env.client.get("/v1/settings/config")).json()


# ---------------------------------------------------------------- 默认与往返


async def test_dialogue_defaults_when_unset(logged_in: TestEnv) -> None:
    body = (await logged_in.client.get("/v1/settings/config")).json()
    assert body["dialogue"] == DEFAULTS


async def test_late_publish_keeps_proactive_delivery_disabled(logged_in: TestEnv) -> None:
    client = logged_in.client
    patch = {"dialogue": {"private_reply_preference": "晚饭后再聊"}}
    early = (await client.put("/v1/settings/draft", json=patch)).json()
    disabled = await _publish(logged_in, {"dialogue": {"proactive_delivery_enabled": False}})
    late = await client.post(
        "/v1/settings/publish", json={"revision": early["revision"], "expected_revision": 0},
    )
    assert late.status_code == 409, late.text
    assert early["base_revision"] == 0
    current = (await client.get("/v1/settings/config")).json()
    assert current["revision"] == disabled["revision"]
    assert current["dialogue"]["proactive_delivery_enabled"] is False
    assert current["dialogue"]["private_reply_preference"] == ""

    fresh = (await client.put("/v1/settings/draft", json=patch)).json()
    assert fresh["base_revision"] == disabled["revision"]
    retry = await client.post(
        "/v1/settings/publish",
        json={"revision": fresh["revision"], "expected_revision": fresh["base_revision"]},
    )
    assert retry.status_code == 200
    result = (await client.get("/v1/settings/config")).json()["dialogue"]
    assert result["proactive_delivery_enabled"] is False
    assert result["private_reply_preference"] == "晚饭后再聊"


async def test_concurrent_policy_drafts_only_one_publishes_on_same_base(logged_in: TestEnv) -> None:
    client = logged_in.client
    base = await _publish(logged_in, {"dialogue": {"proactive_delivery_enabled": False}})
    drafts = await asyncio.gather(*(
        client.put("/v1/settings/draft", json={"dialogue": {"proactive_daily_limit": limit}})
        for limit in (0, 3)
    ))
    assert [d.status_code for d in drafts] == [200, 200]
    assert len({d.json()["revision"] for d in drafts}) == 2
    assert {d.json()["base_revision"] for d in drafts} == {base["revision"]}
    results = await asyncio.gather(*(
        client.post("/v1/settings/publish", json={
            "revision": draft.json()["revision"], "expected_revision": base["revision"],
        }) for draft in drafts
    ))
    assert sorted(r.status_code for r in results) == [200, 409]
    current = (await client.get("/v1/settings/config")).json()
    winner = next(i for i, result in enumerate(results) if result.status_code == 200)
    assert current["revision"] == drafts[winner].json()["revision"]
    assert current["dialogue"]["proactive_daily_limit"] == (0, 3)[winner]
    assert current["dialogue"]["proactive_delivery_enabled"] is False


async def test_private_preference_supersedes_old_always_reply(logged_in: TestEnv) -> None:
    await _publish(logged_in, {"dialogue": {"private_may_stay_silent": False}})
    for preference in ("我更喜欢晚饭后再聊", ""):
        body = await _publish(logged_in, {"dialogue": {"private_reply_preference": preference}})
        assert body["dialogue"]["private_reply_preference"] == preference
        assert body["dialogue"]["private_may_stay_silent"] is True


async def test_cannot_enable_retired_group_reply_rule(logged_in: TestEnv) -> None:
    result = await logged_in.client.put(
        "/v1/settings/draft", json={"dialogue": {"group_mention_requires_reply": True}}
    )
    assert result.status_code == 422
    current = (await logged_in.client.get("/v1/settings/config")).json()["dialogue"]
    assert current["group_mention_requires_reply"] is False


async def test_dialogue_roundtrip(logged_in: TestEnv) -> None:
    body = await _publish(
        logged_in,
        {
            "dialogue": {
                "direct_inbound_debug": True,
                "group_turn_budget": 5,
                "proactive_daily_limit": 1,
                "quiet_start_minute": 1320,  # 22:00
                "quiet_end_minute": 420,  # 07:00
                "tools_enabled": True,
                "browser_search_enabled": True,
                "bilibili_search_enabled": True,
                "inbound_merge_enabled": False,
                "reply_when_available": False,
            }
        },
    )
    assert body["dialogue"] == {
        "direct_inbound_debug": True,
        "group_turn_budget": 5,
        "proactive_daily_limit": 1,
        "quiet_start_minute": 1320,
        "quiet_end_minute": 420,
        "private_reply_preference": "",
        "private_may_stay_silent": True,
        "group_mention_requires_reply": False,
        "rest_may_skip": True,
        "group_attention_deferred": True,
        "inbound_merge_enabled": False,
        "reply_when_available": False,
        "proactive_delivery_enabled": True,
        "group_reply_delivery_enabled": True,
        "tools_enabled": True,
        "browser_search_enabled": True,
        "bilibili_search_enabled": True,
        "voice_preference": "",
        "voice_willingness": "natural",
        "call_voices": {},
        "voice": {
            "kind": None,
            "voice_id": None,
            "reference_asset_id": None,
            "speed": 1.0,
            "vol": 1.0,
            "pitch": 0,
            "emotion": None,
        },
    }


async def test_independent_console_pages_preserve_other_dialogue_settings(
    logged_in: TestEnv,
) -> None:
    """分区只提交本页字段，其他分区先前发布的非默认设置应继续生效。"""
    expected = dict(DEFAULTS)
    for patch in (
        {"voice_willingness": "reserved"},
        {"proactive_daily_limit": 5, "inbound_merge_enabled": False},
        {"group_reply_delivery_enabled": True, "group_turn_budget": 7},
        {"tools_enabled": 1, "browser_search_enabled": 1, "bilibili_search_enabled": 1},
        {"voice_willingness": "expressive"},
        {"group_reply_delivery_enabled": False},
        {"browser_search_enabled": 0},
    ):
        expected.update(patch)
        body = await _publish(logged_in, {"dialogue": patch})
        assert body["dialogue"] == expected
        assert isinstance(body["dialogue"]["browser_search_enabled"], bool)


async def test_group_reply_delivery_is_exposed_and_settable(logged_in: TestEnv) -> None:
    """群聊回复投递开关在设置面**读得到、也改得了**。

    它必须和 `proactive_delivery_enabled` 走同一条路：`GET /v1/settings/config`
    的 `dialogue` 段暴露、`PUT /v1/settings/draft` 收、发布后读回新值。
    只写不读（或只在代码里能改）等于用户没有开关。
    """
    body = await _publish(
        logged_in, {"dialogue": {"group_reply_delivery_enabled": True}}
    )
    assert body["dialogue"]["group_reply_delivery_enabled"] is True

    # 改回去同样要生效——不能只接受"打开"
    body = await _publish(
        logged_in, {"dialogue": {"group_reply_delivery_enabled": False}}
    )
    assert body["dialogue"]["group_reply_delivery_enabled"] is False


async def test_dialogue_partial_update_keeps_other_fields(logged_in: TestEnv) -> None:
    await _publish(
        logged_in, {"dialogue": {"group_turn_budget": 5, "proactive_daily_limit": 1}}
    )
    body = await _publish(logged_in, {"dialogue": {"group_turn_budget": 8}})

    assert body["dialogue"]["group_turn_budget"] == 8
    assert body["dialogue"]["proactive_daily_limit"] == 1, "没传的字段被重置了"


async def test_three_sections_do_not_interfere(logged_in: TestEnv) -> None:
    """④⑧⑤ 三段共用一份修订。改其中一段不该动到另两段。"""
    await _publish(
        logged_in,
        {
            "memory": {"rerank_top_n": 7},
            "life": {"max_live_plans": 2},
            "dialogue": {"group_turn_budget": 5},
        },
    )
    body = await _publish(logged_in, {"dialogue": {"proactive_daily_limit": 1}})

    assert body["memory"]["rerank_top_n"] == 7, "改对话策略时记忆策略被重置"
    assert body["life"]["max_live_plans"] == 2, "改对话策略时生活策略被重置"
    assert body["dialogue"]["group_turn_budget"] == 5


# ---------------------------------------------------------------- 校验


@pytest.mark.parametrize(
    ("field", "value"),
    [
        ("group_turn_budget", 0),
        ("group_turn_budget", 99),
        ("proactive_daily_limit", -1),
        ("proactive_daily_limit", 50),
        ("quiet_start_minute", -1),
        ("quiet_start_minute", 1440),
        ("quiet_end_minute", 2000),
    ],
)
async def test_out_of_range_is_rejected(
    logged_in: TestEnv, field: str, value: float
) -> None:
    response = await logged_in.client.put(
        "/v1/settings/draft", json={"dialogue": {field: value}}
    )
    assert response.status_code == 422, response.text


def test_dirty_value_is_clamped_on_read() -> None:
    policy = _dialogue_policy(
        {
            "group_turn_budget": 999,
            "proactive_daily_limit": -3,
            "quiet_start_minute": "oops",
            "quiet_end_minute": 5000,
        }
    )
    assert policy.group_turn_budget == 20
    assert policy.proactive_daily_limit == 0
    assert policy.quiet_start_minute == DEFAULTS["quiet_start_minute"]
    assert policy.quiet_end_minute == 1439


def test_quiet_minutes_convert_to_time() -> None:
    policy = DialoguePolicy(quiet_start_minute=1320, quiet_end_minute=420)
    assert policy.quiet_start == (22, 0)
    assert policy.quiet_end == (7, 0)


# ---------------------------------------------------------------- 真的用上了


def test_group_budget_changes_decision() -> None:
    """同一个场景，预算不同结论不同——这才证明预算真的在起作用。

    场景：不是被点名（豁免前提不成立）、但接角色的话说（本该可答）。
    预算 3 且已说 3 次 → 被硬规则挡成 silence；
    预算 5 且已说 3 次 → 进入弹性区间 reply(hard=False)。
    如果只断言"都是 silence"（因为没点名），就证明不了预算生效——
    那正是假绿的典型写法。
    """
    engine = DecisionEngine()

    def decide(budget: int):  # noqa: ANN202
        return engine.decide(
            DecisionContext(
                is_group=True,
                mentioned=False,
                addressed_to_actor=True,
                is_question=True,
                recent_actor_turns=3,
                has_meaningful_text=True,
                group_turn_budget=budget,
            )
        )

    tight = decide(3)
    loose = decide(5)
    assert tight.decision.value == "silence", tight.reason
    assert "上限" in tight.reason, tight.reason
    assert loose.decision.value == "reply", loose.reason
    assert loose.hard is False, "进入弹性区间才允许模型参与"


def test_mention_still_exempts_budget() -> None:
    """被点名时豁免频率限制——预算再小也要答。这是预算的边界。"""
    result = DecisionEngine().decide(
        DecisionContext(
            is_group=True,
            mentioned=True,
            addressed_to_actor=True,
            is_question=True,
            recent_actor_turns=99,
            has_meaningful_text=True,
            group_turn_budget=1,
        )
    )
    assert result.decision.value == "reply"
    assert result.hard is True


async def test_quiet_hours_honor_policy(logged_in: TestEnv) -> None:
    """免打扰时段真的按策略走。

    策略改成 22:00-07:00 后，22:30 应当被挡；默认 23:00-08:00 时不该挡。
    """
    async with session_scope() as session:
        wide = ProactivityService(
            session,
            actor_id=ACTOR,
            policy=DialoguePolicy(quiet_start_minute=1320, quiet_end_minute=420),
        )
        # 2026-10-28 22:30 Asia/Shanghai = 14:30 UTC
        at_2230 = datetime(2026, 10, 28, 14, 30, tzinfo=UTC)
        decision = await wide.gate(
            subject_id="subj_dialogue_test",
            now=at_2230,
            channel_can_proactive=True,
            subject_timezone="Asia/Shanghai",
        )
        assert not decision.allowed
        assert any("勿扰" in r for r in decision.reasons), decision.reasons

        # 默认策略（23:00 起）在 22:30 不该因免打扰被挡
        default = ProactivityService(session, actor_id=ACTOR)
        decision2 = await default.gate(
            subject_id="subj_dialogue_test",
            now=at_2230,
            channel_can_proactive=True,
            subject_timezone="Asia/Shanghai",
        )
        assert not any("勿扰" in r for r in decision2.reasons), decision2.reasons


async def test_daily_limit_zero_blocks_all(logged_in: TestEnv) -> None:
    """日限额设成 0 = 完全不要主动联系。"""
    async with session_scope() as session:
        off = ProactivityService(
            session, actor_id=ACTOR, policy=DialoguePolicy(proactive_daily_limit=0)
        )
        decision = await off.gate(
            subject_id="subj_dialogue_test",
            now=datetime(2026, 10, 28, 4, 0, tzinfo=UTC),  # 12:00 上海，非勿扰
            channel_can_proactive=True,
            subject_timezone="Asia/Shanghai",
        )
        assert not decision.allowed
        assert any("上限" in r for r in decision.reasons), decision.reasons


async def test_explicit_override_beats_policy(logged_in: TestEnv) -> None:
    """调用方显式传的值优先于策略——特殊场景仍可覆盖。"""
    async with session_scope() as session:
        svc = ProactivityService(
            session, actor_id=ACTOR, policy=DialoguePolicy(proactive_daily_limit=0)
        )
        decision = await svc.gate(
            subject_id="subj_dialogue_test",
            now=datetime(2026, 10, 28, 4, 0, tzinfo=UTC),
            daily_limit=5,
            channel_can_proactive=True,
            subject_timezone="Asia/Shanghai",
        )
        assert decision.allowed, decision.reasons


# ---------------------------------------------------------------- 接线回归


class _FakeConfig:
    """只实现 effective() 的最小替身。"""

    def __init__(self, budget: int) -> None:
        self._budget = budget
        self.calls = 0

    async def effective(self):  # noqa: ANN202
        from types import SimpleNamespace

        self.calls += 1
        return SimpleNamespace(
            dialogue=SimpleNamespace(group_turn_budget=self._budget)
        )


async def test_web_chat_reads_budget_from_config() -> None:
    """Web 聊天路径必须真的**读配置**得到预算。

    这条是给一个真实 bug 收尸：早先这里读 ``app.state.config_service``，
    那个属性根本不存在，于是 try/except 永远走 except 分支、永远返回默认值。
    表面上"有回退很安全"，实际是**设置从来没生效过**。

    只断言"读不到时返回默认"是不够的——那样这个 bug 依然绿。
    必须同时断言"读得到时用的是配置里的值"。
    """
    fake = _FakeConfig(7)
    assert await _group_turn_budget(fake) == 7
    assert fake.calls == 1, "根本没有去读配置"


async def test_web_chat_falls_back_when_config_broken() -> None:
    """配置读失败退回默认，不阻断对话——但这是退路，不是常态。"""
    assert await _group_turn_budget(object()) == DecisionContext.group_turn_budget


# ---------------------------------------------------------------- 沉默要能解释

# 她选择不回时，后端一直记着 handled_as / handled_reason，但**接口不返回**，
# 前端也不显示。用户看到的是一条没人理的消息，像故障。
# DESIGN 的原则是「沉默和失败都要能被解释」，这条是它的落地。


async def test_silence_reason_is_exposed_to_client(logged_in: TestEnv) -> None:
    """沉默时接口必须返回 handled_as 与理由，前端才能解释。"""

    from ling.infra.db import session_scope
    from ling.infra.models import Message

    # 直接造一条"她看见了但没回"的记录（模拟她选了沉默）
    created = await logged_in.client.post("/v1/sessions", json={"title": "沉默"})
    window_id = created.json()["session_id"]
    async with session_scope() as session:
        session.add(
            Message(
                id="msg_silence_probe",
                window_id=window_id,
                role="user",
                text="我自己去看电影了",
                sequence=1,
                state="completed",
                handled_as="ignored",
                handled_reason="你自个儿去，我没必要回话",
            )
        )

    r = await logged_in.client.get(f"/v1/sessions/{window_id}/messages")
    assert r.status_code == 200, r.text
    msgs = r.json()["messages"]
    row = next(m for m in msgs if m["message_id"] == "msg_silence_probe")
    assert row["handled_as"] == "ignored", "接口没暴露处置结果，前端无法解释沉默"
    assert row["handled_reason"] == "你自个儿去，我没必要回话"


async def test_replied_message_also_carries_reason(logged_in: TestEnv) -> None:  # noqa: ARG001
    """回了的时候也带上理由——事后能复盘"当时为什么这么说"。"""
    from ling.infra.db import session_scope
    from ling.infra.models import Message

    created = await logged_in.client.post("/v1/sessions", json={"title": "回复"})
    window_id = created.json()["session_id"]
    async with session_scope() as session:
        session.add(
            Message(
                id="msg_reply_probe", window_id=window_id, role="user",
                text="在吗", sequence=1, state="completed",
                handled_as="replied", handled_reason="状态还行，聊两句",
            )
        )
    r = await logged_in.client.get(f"/v1/sessions/{window_id}/messages")
    row = next(m for m in r.json()["messages"] if m["message_id"] == "msg_reply_probe")
    assert row["handled_as"] == "replied"
    assert row["handled_reason"] == "状态还行，聊两句"


# ---------------------------------------------------------------- 处置结果按实际校正

# `handled_as` 原本在消息**创建时**按"她的决定"写（决定回 → replied）。
# 但决定回不等于真的回了：用户可能在生成到一半按停止，那时一个字都没发出去。
# 记意图却让外面读成结果，就是假的完整感。


async def _seed_turn(client, messages: list[tuple[str, str]]) -> tuple[str, str]:
    """造一条 turn + 若干消息，返回 (window_id, turn_id)。"""
    from ling.infra.db import session_scope
    from ling.infra.models import Message, Turn

    created = await client.post("/v1/sessions", json={"title": "校正"})
    window_id = created.json()["session_id"]
    turn_id = "turn_correct_probe"
    async with session_scope() as session:
        session.add(
            Turn(
                id=turn_id,
                window_id=window_id,
                client_turn_id=turn_id,
                state="completed",
                config_revision=1,
            )
        )
        for seq, (role, handled) in enumerate(messages, start=1):
            session.add(
                Message(
                    id=f"msg_correct_{seq}",
                    window_id=window_id,
                    # 必须带上：校正是按 turn_id 找用户消息的
                    turn_id=turn_id,
                    role=role,
                    text="x",
                    sequence=seq,
                    state="completed",
                    handled_as=handled or None,
                )
            )
    return window_id, turn_id


async def test_stopped_turn_does_not_claim_replied(logged_in: TestEnv) -> None:
    """被打断且没有内容时，不能标成 replied。"""
    from ling.domains.conversation.service import ConversationService
    from ling.infra.db import session_scope

    _, turn_id = await _seed_turn(logged_in.client, [("user", "replied"), ("actor", None)])
    async with session_scope() as session:
        await ConversationService(session, actor_id="actor_ling").correct_handled_for_turn(
            turn_id, outcome="stopped", reason="被中断"
        )
    async with session_scope() as session:
        from sqlalchemy import select

        from ling.infra.models import Message

        row = (
            await session.execute(
                select(Message).where(Message.id == "msg_correct_1")
            )
        ).scalars().first()
    assert row is not None
    assert row.handled_as == "stopped", f"打断了却仍说回过：{row.handled_as}"
    assert row.handled_reason == "被中断"


async def test_ignored_is_not_overwritten_by_replied(logged_in: TestEnv) -> None:
    """她自己决定不回的那条，不能被后续校正改成"回了"。"""
    from sqlalchemy import select

    from ling.domains.conversation.service import ConversationService
    from ling.infra.db import session_scope
    from ling.infra.models import Message

    _, turn_id = await _seed_turn(logged_in.client, [("user", "ignored")])
    async with session_scope() as session:
        await ConversationService(session, actor_id="actor_ling").correct_handled_for_turn(
            turn_id, outcome="replied"
        )
    async with session_scope() as session:
        row = (
            await session.execute(select(Message).where(Message.id == "msg_correct_1"))
        ).scalars().first()
    assert row is not None
    assert row.handled_as == "ignored", "沉默被改成了回过"


async def test_voice_willingness_roundtrip(logged_in: TestEnv) -> None:
    """说话倾向三档**真的存得进去、读得回来**。

    这一条存在的理由不是"再测一遍读写"，而是一个具体的失败：
    `GET /settings/config` 一直在回 `voice_willingness`，服务层
    （`service.py::_DIALOGUE_ENUM_KEYS`）也认它，但写入入口
    `DialoguePolicyIn` **从没声明过这个字段**。而 `save_draft` 用
    `model_dump(exclude_none=True)` —— pydantic 把未声明的键静默丢掉，
    于是「选了档位 → 保存成功 → 刷新回到 natural」，界面上一切正常。

    ## 为什么三档都要试，不能只试一档

    只测 `expressive` 的话，一个"恒写 natural"的实现也能过（默认值恰好对）。
    必须有一个**远离默认值**的取值：`reserved` 与 `expressive` 在数值上
    分居两端，把默认值夹在中间。任何一个实现若把字段写成常量，都会被其中
    至少一档抓到。
    """
    for level in ("reserved", "expressive", "natural"):
        body = await _publish(logged_in, {"dialogue": {"voice_willingness": level}})
        assert body["dialogue"]["voice_willingness"] == level, (
            f"存 {level} 读回来是 {body['dialogue']['voice_willingness']}——"
            f"说明写入链路把这个字段丢了"
        )


async def test_optional_voice_preference_can_replace_and_clear_old_advice(logged_in: TestEnv) -> None:
    from ling.capabilities.voice_reply import voice_help

    await _publish(logged_in, {"dialogue": {"voice_willingness": "expressive"}})
    for value in ("读到喜欢的诗时，想试试读给大家听", ""):
        dialogue = (await _publish(logged_in, {"dialogue": {"voice_preference": value}}))["dialogue"]
        assert dialogue["voice_preference"] == value and dialogue["voice_willingness"] == "natural"
        help_text = voice_help(dialogue["voice_willingness"], advice=dialogue["voice_preference"])
        assert ("喜欢的诗" in help_text) == bool(value)
        assert "更愿意开口" not in help_text and "收听条件" in help_text


async def test_unknown_voice_willingness_is_rejected(logged_in: TestEnv) -> None:
    """未知档位不能静默落回默认值——那会让"配错了"表现为"配了没用"。"""
    response = await logged_in.client.put(
        "/v1/settings/draft", json={"dialogue": {"voice_willingness": "loud"}}
    )
    assert response.status_code == 422, response.text


async def test_custom_group_budget_publishes_as_one_value(logged_in):
    for value in ({"minutes": 42, "turns": 23}, "unlimited", 6):
        body = await _publish(logged_in, {"dialogue": {"group_turn_budget": value}})
        assert body["dialogue"]["group_turn_budget"] == value
