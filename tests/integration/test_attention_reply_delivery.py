"""群聊「决定回了」之后必须真的发出去。

## 为什么要这个文件

`handle_attention_tick` 曾经只做一件事：

```python
if result.decision == "replied":
    replied += 1
```

**只计数、不发送**。调度、租约、游标、防刷屏上限、决策与理由全都在，
唯独缺了「构造上下文 → 生成 → 投递」这一段。后果是群里她**永远不会开口**，
而日志里却写着 `decision=replied`——用户看到"她决定回了"，群里什么都没发生。

本文件钉住四条事实：

1. `decision == "replied"` 且配置项 `group_reply_delivery_enabled` 打开 →
   **真的调用了投递**（fake connector 收到消息）
2. 投递失败 → **不标 replied**：消息 `handled_as` 变 `failed`、轮询日志变
   `reply_failed`、tick 汇总里 `replied=0`
3. 配置项显式关闭 → 只决策、不生成、不发送；**payload 里的 `shadow` 不再
   能决定发不发**（否则又是一个改不动行为的假开关）
4. 周期任务的 payload 里不再有 `shadow`：开关只有一个来源——已发布配置
"""

from __future__ import annotations

import asyncio
import logging
from datetime import UTC, datetime
from unittest.mock import AsyncMock, Mock

import pytest
from sqlalchemy import select

from ling.infra.db import session_scope
from ling.infra.models import (
    AttentionPollLogRow,
    Message,
    Persona,
    Window,
    WindowDialogueOverride,
)
from tests.integration.conftest import TestEnv
from tests.integration.conftest import publish_group_reply_delivery as _set_group_reply_delivery
from tests.integration.test_attention_polling import _seed_unseen

pytestmark = pytest.mark.w0_web

GROUP_REF = "onebot:group:88888"
GROUP_REPLY = "好，我在。"


@pytest.fixture(autouse=True)
async def _clean_cursors(logged_in: TestEnv) -> None:  # noqa: ARG001
    """每个用例前清空调度游标。

    `due_windows` 是全局查询：不清的话，别的用例留下的到期窗口会挤进来，
    `handle_attention_tick` 就会处理到本用例没准备的那个窗口。
    """
    from sqlalchemy import delete

    from ling.infra.models import AttentionCursorRow

    async with session_scope() as session:
        await session.execute(delete(AttentionCursorRow))
    yield
    async with session_scope() as session:
        await session.execute(delete(AttentionCursorRow))


class _TwinProfileRouter:
    """同一个 router 要服务两种职责：先决策、再生成。

    真实部署里两者都走 `ModelRouter`（按 profile 选模型）；这里按 profile
    分开返回，避免"决策返回 JSON、生成也返回 JSON"这种假通过。
    """

    def __init__(self, *, reply: str = GROUP_REPLY) -> None:
        self.reply = reply
        self.decision_calls = 0
        self.reply_calls = 0
        self.prompts: list[tuple[str, str]] = []

    async def stream(self, config, *, profile, messages, **kwargs):  # noqa: ANN001, ANN003
        from ling.models.router import StreamOutcome
        from ling.ports.model import ModelChunk

        self.prompts.append(
            (profile, "\n".join(str(message.content) for message in messages))
        )
        if profile == "life.action":
            payload = '{"action":"look","index":1}'
        elif profile == "dialogue.group":
            self.decision_calls += 1
            payload = '{"respond": true, "reason": "群里这话我能接"}'
        else:
            self.reply_calls += 1
            payload = self.reply
        yield ModelChunk(delta=payload), StreamOutcome()
        yield ModelChunk(done=True, finish_reason="stop"), StreamOutcome(text=payload)


class _FakeConnector:
    """最小的渠道连接器：记录收到的消息，可选地明确失败。"""

    connector_id = "onebot"
    instance_id = "onebot-attention-test"

    def __init__(self, *, fail: bool = False) -> None:
        self.sent: list[object] = []
        self.attempted = 0
        self._fail = fail

    def capabilities(self):  # noqa: ANN201
        from ling.contracts.v1 import CapabilityDescriptor

        return CapabilityDescriptor(
            capability_id="fake-attention",
            version="1",
            supports_private=True,
            supports_group=True,
            max_text_length=4000,
            enabled=True,
        )

    async def send(self, message):  # noqa: ANN001, ANN201
        from ling.contracts.v1 import DeliveryReceipt, DeliveryState
        from ling.infra.security import new_id
        from ling.ports.channel import ChannelError, ChannelErrorKind

        self.attempted += 1
        if self._fail:
            # 平台明确拒收 = 确定没发出去（不是 uncertain）
            raise ChannelError(ChannelErrorKind.rejected, "平台拒收：群已解散")
        self.sent.append(message)
        return DeliveryReceipt(
            receipt_id=new_id("rcpt"),
            operation_id=message.operation_id,
            channel=self.connector_id,
            state=DeliveryState.delivered,
            platform_message_id="mid_attention_test",
            observed_at=datetime.now(UTC),
        )


async def _group_window(
    env: TestEnv, *, title: str = GROUP_REF, channel: str = "onebot"
) -> str:
    """建一个真实的群窗口：visibility=group_scope、挂在 onebot 渠道上。"""
    r = await env.client.post("/v1/sessions", json={"title": "群"})
    session_id = r.json()["session_id"]
    async with session_scope() as session:
        row = await session.get(Window, session_id)
        assert row is not None
        row.visibility = "group_scope"
        row.channel = channel
        row.title = title
        row.subject_id = env.subject_id
        row.origin_scope = None
        row.origin_instance_id = None
        row.origin_status = "not_applicable" if channel == "web" else "unknown"
    return session_id


def _install(
    monkeypatch: pytest.MonkeyPatch, *, reply: str = GROUP_REPLY, fail: bool = False
) -> tuple[_TwinProfileRouter, _FakeConnector]:
    from ling import worker

    router = _TwinProfileRouter(reply=reply)
    connector = _FakeConnector(fail=fail)
    monkeypatch.setattr(worker, "_MEMORY_ROUTER", router)
    # 渠道选择是本用例要钉的边界：群回复必须走**窗口所属渠道**，
    # 不能拿 proactive_connector() 顶替。这里用一个可断言的假连接器。
    monkeypatch.setattr(
        worker,
        "_group_reply_connector",
        AsyncMock(side_effect=lambda channel, window_ref: connector if channel == "onebot" else None),
    )
    return router, connector


async def _set_window_persona(
    window_id: str,
    persona_id: str,
    marker: str,
    *,
    extra_overrides: dict[str, object] | None = None,
    typing_chars_per_second: float = 10,
) -> None:
    async with session_scope() as session:
        session.add(
            Persona(
                id=persona_id,
                revision=1,
                name=persona_id,
                display_name=persona_id,
                system_prompt=marker,
                traits={},
                boundaries=[],
                scenario_prompts={},
                published=True,
                typing_chars_per_second=typing_chars_per_second,
            )
        )
        session.add(
            WindowDialogueOverride(
                window_id=window_id,
                revision=1,
                overrides={"persona_id": persona_id, **(extra_overrides or {})},
                updated_by="test",
            )
        )


@pytest.mark.parametrize("new_input", [False, True])
async def test_visible_prefix_can_be_answered_unless_more_input_arrives(logged_in, monkeypatch, new_input):
    from ling import worker
    from ling.domains.attention import DECISION_TEXT_LIMIT

    router, connector = _install(monkeypatch)
    wid = await _group_window(logged_in)
    prior, = await _seed_unseen(wid, ["上次在东街见面"])
    async with session_scope() as db:
        (await db.get_one(Message, prior)).attention_state = "seen"
    padding = "甲" * DECISION_TEXT_LIMIT
    text = f"今晚聚餐{padding}屏外中段{padding}改到周五"
    ids = await _seed_unseen(wid, [text, "下一页的旧话题"], start_seq=2)
    original = router.stream

    async def respond(*args, **kwargs):
        if new_input and kwargs["profile"] == "dialogue.group":
            ids.extend(await _seed_unseen(wid, ["聚餐取消了"], start_seq=4))
        async for event in original(*args, **kwargs):
            yield event

    monkeypatch.setattr(router, "stream", respond)
    await worker.handle_attention_tick({})
    assert router.decision_calls == 1
    decisions = [text for profile, text in router.prompts if profile == "dialogue.group"]
    assert "今晚聚餐" in decisions[0] and "改到周五" in decisions[0]
    if not new_input:
        replies = [text for profile, text in router.prompts if profile not in {"dialogue.group", "life.action"}]
        assert any("今晚聚餐" in text and "改到周五" in text and "上次在东街见面" in text for text in replies)
    assert "屏外中段" not in str(router.prompts)
    assert "下一页的旧话题" not in str(router.prompts)
    assert "聚餐取消了" not in str(router.prompts)
    assert len(ids) == (3 if new_input else 2)
    assert [m.text for m in connector.sent] == ([] if new_input else [GROUP_REPLY])
    async with session_scope() as db:
        for mid in ids[1:]:
            assert (await db.get_one(Message, mid)).attention_state == "unseen"


async def test_replied_decision_really_delivers(
    logged_in: TestEnv, monkeypatch: pytest.MonkeyPatch
) -> None:
    """配置打开 → 真的生成了、真的调用投递、消息真的到了渠道。

    这条是修复的核心验收：回退 `if result.decision == "replied": replied += 1`
    那一版（只计数不发送），或把配置读取改回硬编码关，本用例必须失败。

    这里刻意传 `{"shadow": True}`：配置已经打开，payload 不应该再有任何
    决定权——如果哪天又变成"从 payload 读 shadow"，本用例会红。
    """
    from ling import worker

    router, connector = _install(monkeypatch)
    window_id = await _group_window(logged_in)
    ids = await _seed_unseen(window_id, ["今晚有人一起吃饭吗"])
    # 未设置时，即可向有权限的群投递。

    await worker.handle_attention_tick({"shadow": True})

    assert connector.sent, "决定回应了，却没有任何消息投递出去"
    assert len(connector.sent) == 1
    message = connector.sent[0]
    assert message.text == GROUP_REPLY
    assert message.is_group is True, "群窗口的回复必须按群消息投递"
    assert message.window_ref == GROUP_REF, "投递目标不是这个群的平台标识"
    assert router.decision_calls == 1, "决策调用次数变了"
    assert router.reply_calls >= 1, "决定回应后没有真的生成内容"

    async with session_scope() as session:
        # 消息的处置结果是**投递成功之后**的 replied
        target = await session.get(Message, ids[-1])
        assert target is not None and target.handled_as == "replied", target.handled_as
        # 她的话也要落库（Web 面板与审计都能看到）
        actor_rows = list(
            (
                await session.execute(
                    select(Message).where(
                        Message.window_id == window_id, Message.role == "actor"
                    )
                )
            ).scalars()
        )
        assert actor_rows and actor_rows[-1].text == GROUP_REPLY
        # 轮询日志同样记 replied（这次是真的发出去了）
        log = (
            await session.execute(
                select(AttentionPollLogRow)
                .where(AttentionPollLogRow.window_id == window_id)
                .order_by(AttentionPollLogRow.polled_at.desc())
                .limit(1)
            )
        ).scalar_one()
        assert log.decision == "replied", log.decision


async def test_group_poll_paces_after_receipt_with_the_window_persona(
    logged_in: TestEnv, monkeypatch: pytest.MonkeyPatch,
) -> None:
    from ling import worker
    from ling.capabilities.chunking import PART_DELAY_SECONDS

    parts = ["好。", "就在图书馆旁见。", "嗯。"]
    _, connector = _install(monkeypatch, reply="\n".join(parts))
    window_id = await _group_window(logged_in)
    await _seed_unseen(window_id, ["明天在哪里碰面"])
    await _set_window_persona(window_id, "persona_group_slow", "群聊角色", typing_chars_per_second=2)
    waits: list[tuple[int, float]] = []

    async def observe_delay(seconds: float) -> None:
        waits.append((len(connector.sent), seconds))

    # 只替换 worker 的段间等待，模型和应用内其他任务仍用真实事件循环。
    monkeypatch.setattr(worker, "asyncio", Mock(wraps=asyncio, sleep=observe_delay))
    await worker.handle_attention_tick({})

    assert [message.text for message in connector.sent] == parts
    assert waits == [(1, len(parts[1]) / 2), (2, PART_DELAY_SECONDS)]


async def test_each_group_window_uses_its_persona_for_decision_and_reply(
    logged_in: TestEnv, monkeypatch: pytest.MonkeyPatch
) -> None:
    """一个 tick 内的多个窗口各自固定人格，并在决策与生成间复用。"""
    from ling import worker

    router, _connector = _install(monkeypatch)
    first_window = await _group_window(logged_in, title="onebot:group:11111")
    second_window = await _group_window(logged_in, title="onebot:group:22222")
    await _seed_unseen(first_window, ["群甲需要回应"])
    await _seed_unseen(second_window, ["群乙需要回应"])
    await _set_window_persona(first_window, "persona_group_a", "群甲人格标记")
    await _set_window_persona(second_window, "persona_group_b", "群乙人格标记")
    await _set_group_reply_delivery(logged_in, enabled=True)

    await worker.handle_attention_tick({})

    decision_prompts = [text for profile, text in router.prompts if profile == "dialogue.group"]
    reply_prompts = [text for profile, text in router.prompts if profile != "dialogue.group"]
    assert len(decision_prompts) == 2, router.prompts
    assert len(reply_prompts) == 2, router.prompts
    for prompts in (decision_prompts, reply_prompts):
        assert any("群甲人格标记" in prompt and "群甲需要回应" in prompt for prompt in prompts)
        assert any("群乙人格标记" in prompt and "群乙需要回应" in prompt for prompt in prompts)
        assert all(
            not ("群甲需要回应" in prompt and "群乙人格标记" in prompt)
            and not ("群乙需要回应" in prompt and "群甲人格标记" in prompt)
            for prompt in prompts
        )


async def test_group_attention_applies_window_turn_budget_before_model(
    logged_in: TestEnv, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    """该窗口的人格策略覆盖应在决策时生效，避免无谓的模型调用。"""
    from ling import worker

    router, _connector = _install(monkeypatch)
    window_id = await _group_window(logged_in)
    await _seed_unseen(window_id, ["群里又有人说话了"])
    await _set_window_persona(
        window_id,
        "persona_group_budget",
        "群预算测试人格",
        extra_overrides={"group_turn_budget": 1},
    )
    async with session_scope() as session:
        session.add(
            Message(
                id="msg_group_budget_actor",
                window_id=window_id,
                role="actor",
                text="她刚刚已经说过",
                sequence=90000,
            )
        )

    with caplog.at_level(logging.INFO):
        await worker.handle_attention_tick({})

    window_events = [
        record.attributes for record in caplog.records
        if getattr(record, "event_name", "") == "attention_window_polled"
        and record.attributes.get("window_id") == window_id
    ]
    assert len(window_events) == 1
    assert window_events[0]["decision"] == "ignored"
    assert window_events[0]["reason"]
    assert window_events[0]["delivery"] == "not_attempted"
    assert router.decision_calls == 0, (
        "窗口预算为 1 且近期已发言 1 次时，应在发起模型调用前停止"
    )
    assert router.reply_calls == 0


async def test_delivery_failure_is_not_marked_replied(
    logged_in: TestEnv, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    """投递失败 → **不标 replied**，状态如实反映"决定回但没发出去"。

    只把计数器减一是不够的：消息的 `handled_as` 和轮询日志的 `decision`
    都写在 `poll_window` 里（那时还不知道投递结果），失败路径必须改回来，
    否则运维会把"她根本没发出去"读成"她回了但没人看见"。
    """
    from ling import worker

    router, connector = _install(monkeypatch, fail=True)
    window_id = await _group_window(logged_in)
    ids = await _seed_unseen(window_id, ["在吗，帮我看看这个"])
    await _set_group_reply_delivery(logged_in, enabled=True)

    with caplog.at_level(logging.INFO):
        await worker.handle_attention_tick({})

    assert connector.attempted == 1, "没有尝试投递，失败不是投递造成的"
    assert connector.sent == []
    assert router.reply_calls >= 1, "没有生成就去投递了"

    async with session_scope() as session:
        target = await session.get(Message, ids[-1])
        assert target is not None
        assert target.handled_as != "replied", "投递失败却标了 replied"
        assert target.handled_as == "failed", target.handled_as
        assert "没发出去" in (target.handled_reason or "")
        log = (
            await session.execute(
                select(AttentionPollLogRow)
                .where(AttentionPollLogRow.window_id == window_id)
                .order_by(AttentionPollLogRow.polled_at.desc())
                .limit(1)
            )
        ).scalar_one()
        assert log.decision == "reply_failed", log.decision

    # tick 汇总不能把它算成"回了"
    completed = [
        record
        for record in caplog.records
        if getattr(record, "event_name", "") == "attention_tick_completed"
    ]
    assert completed, "没有 tick 汇总事件"
    attrs = getattr(completed[-1], "attributes", {})
    assert attrs.get("replied") == 0, attrs
    assert attrs.get("reply_failed") == 1, attrs

    window_events = [
        record
        for record in caplog.records
        if getattr(record, "event_name", "") == "attention_window_polled"
    ]
    assert window_events, "没有窗口级事件"
    window_attrs = getattr(window_events[-1], "attributes", {})
    assert window_attrs.get("decision") == "reply_failed", window_attrs
    assert window_attrs.get("reply_failure"), "失败原因被吞掉了"


async def test_disabled_config_only_counts_reply_without_delivery(
    logged_in: TestEnv,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """配置显式关闭 → 只决策、不生成、不发送，只计数。

    `decision=replied` 在这里
    只表示"她决定回"，不等于"已经发出去了"。

    这里刻意传 `{"shadow": False}`：payload 已经不是开关（旧版本靠它
    才会真发）。把配置读取改回硬编码、或退回从 payload 读 shadow，
    本用例都必须红。
    """
    from ling import worker

    router, connector = _install(monkeypatch)
    window_id = await _group_window(logged_in)
    await _set_group_reply_delivery(logged_in, enabled=False)
    ids = await _seed_unseen(window_id, ["随便聊聊"])

    with caplog.at_level(logging.INFO):
        await worker.handle_attention_tick({"shadow": False})

    assert connector.attempted == 0, "配置已关，却擅自投递了"
    assert connector.sent == []
    assert router.decision_calls == 1
    assert router.reply_calls == 0, "配置没开就不该花生成调用"

    async with session_scope() as session:
        target = await session.get(Message, ids[-1])
        assert target is not None and target.handled_as == "replied"
        log = (
            await session.execute(
                select(AttentionPollLogRow)
                .where(AttentionPollLogRow.window_id == window_id)
                .order_by(AttentionPollLogRow.polled_at.desc())
                .limit(1)
            )
        ).scalar_one()
        assert log.decision == "replied", log.decision

    # tick 汇总：算作"决定回了"，且没有失败尝试
    completed = [
        record
        for record in caplog.records
        if getattr(record, "event_name", "") == "attention_tick_completed"
    ]
    assert completed, "没有 tick 汇总事件"
    attrs = getattr(completed[-1], "attributes", {})
    assert attrs.get("replied") == 1, attrs
    assert attrs.get("reply_failed") == 0, attrs
    assert attrs.get("reply_delivery_enabled") is False, attrs


async def test_attention_tick_periodic_payload_has_no_shadow() -> None:
    """周期任务不该再用 payload 里的 shadow 决定发不发。

    开关只有一个来源：已发布配置 `group_reply_delivery_enabled`。
    写死 `{"shadow": True}`（"决定回了"永远停在日志里）和写死
    `{"shadow": False}`（这次的临时修法）是同一类毛病——硬编码，
    用户没有开关可选。
    """
    from ling.worker import PERIODIC_JOBS

    job = next(j for j in PERIODIC_JOBS if j.topic == "attention.tick")
    assert job.payload == {}, f"attention.tick 的 payload 又有硬编码开关：{job.payload}"


async def test_proactive_collect_periodic_payload_has_no_shadow() -> None:
    """`proactive.collect` 的 payload 里不该再有装饰性的 shadow。

    它只登记候选；发不发由 `proactive.dispatch` + `proactive_delivery_enabled`
    决定。留着一个改不动任何行为的开关只会误导人。
    """
    from ling.worker import PERIODIC_JOBS

    job = next(j for j in PERIODIC_JOBS if j.topic == "proactive.collect")
    assert "shadow" not in job.payload, job.payload

