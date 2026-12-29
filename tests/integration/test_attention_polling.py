"""群聊轮询：刷到才看，一次轮询最多一次决策调用。

用户需求：「群聊可以以一定频率轮询（模拟人），如果"设定"她目前在看这个群聊，
轮询频率加快（实时聊天但又不是每条都触发 llm 节省成本）」。

本文件逐条钉住验收标准：

1. 无未读 → **0 次调用**
2. 同一窗口 20 条未读 → **1 次调用**（不是 20 次）
3. 双 worker 不重复处理同一窗口（租约）
4. 失败**不推进游标、不标已看**
5. 调用下降率可复核（20 → 1）
"""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from types import SimpleNamespace

import pytest

from ling.domains.attention.service import (
    INTEREST_WATCH_REASON,
    MAX_BATCH,
    GroupAttentionScheduler,
    build_batch_text,
)
from ling.domains.conversation.service import ConversationService
from ling.infra.db import session_scope
from ling.infra.models import AttentionCursorRow, Message, Window
from ling.ports.config import LifePolicy
from tests.integration.conftest import TestEnv

pytestmark = pytest.mark.w0_web

ACTOR = "actor_ling"


class _Chooser:
    """记录调用次数；可配置为抛错。"""

    def __init__(self, *, respond: bool = False, reason: str = "刷了一下", boom: bool = False) -> None:
        self.calls: list[str] = []
        # 群聊决策会带上"最近说话的人"，记下来供断言
        self.speakers: list[str | None] = []
        self._respond = respond
        self._reason = reason
        self._boom = boom

    async def __call__(self, batch_text: str, speaker_subject_id: str | None = None):  # noqa: ANN204
        self.calls.append(batch_text)
        self.speakers.append(speaker_subject_id)
        if self._boom:
            raise RuntimeError("模型挂了")
        return SimpleNamespace(respond=self._respond, reason=self._reason, model_participated=True)


@pytest.fixture(autouse=True)
async def _clean_cursors(logged_in: TestEnv) -> None:  # noqa: ARG001
    """每个用例前清空调度游标。

    这些测试都会建游标，而 `due_windows` 是全局查询——不清的话
    上一个用例留下的聚焦窗口会排到前面，顺序断言就会指向错误的窗口。
    """
    from sqlalchemy import delete

    from ling.infra.models import AttentionCursorRow

    async with session_scope() as session:
        await session.execute(delete(AttentionCursorRow))
    yield
    async with session_scope() as session:
        await session.execute(delete(AttentionCursorRow))


async def _group_window(env: TestEnv, title: str = "群") -> str:
    from sqlalchemy import update

    r = await env.client.post("/v1/sessions", json={"title": title})
    session_id = r.json()["session_id"]
    async with session_scope() as session:
        await session.execute(
            update(Window).where(Window.id == session_id).values(visibility="group_scope")
        )
    return session_id


async def _seed_unseen(
    window_id: str,
    texts: list[str],
    *,
    start_seq: int = 1,
    senders: list[str | None] | None = None,
) -> list[str]:
    """直接写未读消息。跳过 HTTP 入站是为了单独验证调度器。"""
    ids: list[str] = []
    async with session_scope() as session:
        for i, text in enumerate(texts):
            mid = f"msg_poll_{window_id[-6:]}_{start_seq + i}"
            session.add(
                Message(
                    id=mid,
                    window_id=window_id,
                    role="user",
                    text=text,
                    sequence=start_seq + i,
                    state="completed",
                    attention_state="unseen",
                    sender_subject_id=(
                        senders[i] if senders and i < len(senders) else None
                    ),
                )
            )
            ids.append(mid)
    return ids


# ---------------------------------------------------------------- 1 & 2


async def test_empty_window_costs_zero_calls(logged_in: TestEnv) -> None:  # noqa: ARG001
    """没有未读就不该调模型。轮询本身是免费的。"""
    window_id = await _group_window(logged_in, "空群")
    chooser = _Chooser()

    async with session_scope() as session:
        scheduler = GroupAttentionScheduler(session, actor_id=ACTOR)
        result = await scheduler.poll_window(window_id, chooser=chooser)

    assert result.unseen_count == 0
    assert result.llm_calls == 0
    assert chooser.calls == [], "没有未读却调了模型"


async def test_twenty_messages_cost_one_call(logged_in: TestEnv) -> None:  # noqa: ARG001
    """20 条未读 → **1 次**决策调用。这是省钱的唯一来源。"""
    window_id = await _group_window(logged_in, "热闹群")
    await _seed_unseen(window_id, [f"群友第{i}句话" for i in range(20)])
    chooser = _Chooser()

    async with session_scope() as session:
        scheduler = GroupAttentionScheduler(session, actor_id=ACTOR)
        result = await scheduler.poll_window(window_id, chooser=chooser)

    assert result.unseen_count == 20
    assert result.llm_calls == 1, f"实际调了 {result.llm_calls} 次"
    assert result.baseline_calls == 20, "影子基线应是每条一次"
    assert len(chooser.calls) == 1
    # 验收第 5 条：下降率可复核
    assert result.saved_calls == 19


async def test_more_than_max_batch_is_capped(logged_in: TestEnv) -> None:  # noqa: ARG001
    """一次最多看 MAX_BATCH 条，剩下的留到下一轮。"""
    window_id = await _group_window(logged_in, "刷屏群")
    await _seed_unseen(window_id, [f"消息{i}" for i in range(MAX_BATCH + 5)])
    chooser = _Chooser()

    async with session_scope() as session:
        scheduler = GroupAttentionScheduler(session, actor_id=ACTOR)
        result = await scheduler.poll_window(window_id, chooser=chooser)

    assert result.unseen_count == MAX_BATCH
    assert result.llm_calls == 1


# ---------------------------------------------------------------- 3 双 worker


async def test_lease_prevents_double_processing(logged_in: TestEnv) -> None:  # noqa: ARG001
    """两个 worker 同时取到期窗口，不该拿到同一个。

    `SKIP LOCKED` + 租约。重复处理 = 重复调模型 = 白花钱。
    """
    a = await _group_window(logged_in, "群A")
    b = await _group_window(logged_in, "群B")

    now = datetime.now(UTC)
    async with session_scope() as session:
        s1 = GroupAttentionScheduler(session, actor_id=ACTOR)
        await s1.ensure_cursor(a, now=now)
        await s1.ensure_cursor(b, now=now)

    async with session_scope() as session:
        first = await GroupAttentionScheduler(session, actor_id=ACTOR).due_windows(now=now, limit=1)
    async with session_scope() as session:
        second = await GroupAttentionScheduler(session, actor_id=ACTOR).due_windows(now=now, limit=10)

    assert len(first) == 1
    assert first[0] not in second, f"同一窗口被两个 worker 取了：{first} / {second}"


async def test_lease_expires_so_window_can_be_retried(logged_in: TestEnv) -> None:  # noqa: ARG001
    """租约过期后可以重取——否则 worker 崩了窗口就永远卡住。"""
    window_id = await _group_window(logged_in, "卡住群")
    now = datetime.now(UTC)
    async with session_scope() as session:
        await GroupAttentionScheduler(session, actor_id=ACTOR).ensure_cursor(window_id, now=now)
    async with session_scope() as session:
        got = await GroupAttentionScheduler(session, actor_id=ACTOR).due_windows(now=now)
    assert window_id in got

    # 租约到期之后
    later = now + timedelta(minutes=5)
    async with session_scope() as session:
        again = await GroupAttentionScheduler(session, actor_id=ACTOR).due_windows(now=later)
    assert window_id in again, "租约到期后窗口仍取不到，会永久卡住"


# ---------------------------------------------------------------- 4 失败不写"看过"


async def test_failure_does_not_mark_seen(logged_in: TestEnv) -> None:  # noqa: ARG001
    """模型失败时**绝不**标已看。

    标了就等于"她看过但没回"，那批消息再也不会被看到，而且没人知道。
    """
    window_id = await _group_window(logged_in, "失败群")
    ids = await _seed_unseen(window_id, ["消息一", "消息二"])
    chooser = _Chooser(boom=True)

    async with session_scope() as session:
        scheduler = GroupAttentionScheduler(session, actor_id=ACTOR)
        result = await scheduler.poll_window(window_id, chooser=chooser)

    assert result.decision == "failed"
    assert result.llm_calls == 1

    async with session_scope() as session:
        rows = (
            await session.execute(Message.__table__.select().where(Message.id.in_(ids)))
        ).all()
        for row in rows:
            assert row.attention_state == "unseen", "失败却标了已看"
        svc = ConversationService(session, actor_id=ACTOR)
        assert len(await svc.unseen_messages(window_id)) == 2


async def test_poll_fallback_is_not_a_successful_read(logged_in: TestEnv) -> None:
    from ling.kernel.autonomy import ModelStatus, TurnChoice

    window_id = await _group_window(logged_in)
    (mid,) = await _seed_unseen(window_id, ["这句没送到模型"])

    async def fallback(*args, **kwargs):
        return TurnChoice(respond=False, reason="未点名", model_status=ModelStatus.unbound,
                          skip_code="group_not_addressed")

    async with session_scope() as session:
        result = await GroupAttentionScheduler(session, actor_id=ACTOR).poll_window(window_id, chooser=fallback)
        row = await session.get(Message, mid)
        assert row.seen_at is None and row.attention_state == "unseen" and row.handled_as is None
        assert result.read_count == 0 and result.decision == "failed"
        assert result.diagnostic_reason == "group_poll_retry" and result.diagnostic_next_check
        # 确认仍有机会在下次查看时处理同一条原件。
        retry = await GroupAttentionScheduler(session, actor_id=ACTOR).poll_window(window_id, chooser=_Chooser())
        assert retry.read_count == 1 and row.seen_at is not None and row.attention_state == "seen"


async def test_poll_only_reads_the_visible_part_of_a_long_batch(logged_in: TestEnv) -> None:
    from ling.domains.attention import DECISION_TEXT_LIMIT

    window_id = await _group_window(logged_in)
    first, second = await _seed_unseen(window_id, ["字" * DECISION_TEXT_LIMIT, "下一条"])
    chooser = _Chooser()
    async with session_scope() as session:
        result = await GroupAttentionScheduler(session, actor_id=ACTOR).poll_window(window_id, chooser=chooser)
        assert chooser.calls == ["字" * DECISION_TEXT_LIMIT]
        assert result.read_count == 1
        assert (await session.get(Message, first)).attention_state == "seen"
        assert (await session.get(Message, second)).attention_state == "unseen"


async def test_follow_up_hint_cannot_push_another_speaker_out_of_the_decision(
    logged_in: TestEnv, monkeypatch: pytest.MonkeyPatch,
) -> None:
    from unittest.mock import AsyncMock

    from ling.domains.attention import DECISION_TEXT_LIMIT
    from ling.domains.attention.exchange import FOLLOWING, GroupExchange

    window_id = await _group_window(logged_in)
    texts = ["甲" * (DECISION_TEXT_LIMIT - 100), "乙的补充"]
    first, second = await _seed_unseen(window_id, texts, senders=["a", "b"])
    monkeypatch.setattr("ling.domains.attention.service.previous_group_exchange",
                        AsyncMock(return_value=GroupExchange("reply", "此前的对话")))
    chooser = AsyncMock(return_value=SimpleNamespace(respond=False, reason="看看", model_participated=True))
    async with session_scope() as session:
        (await session.get(Message, first)).handled_reason = FOLLOWING + "reply"
        await session.flush()
        result = await GroupAttentionScheduler(session, actor_id=ACTOR).poll_window(
            window_id, chooser=chooser, exchange_authorized=AsyncMock(return_value=True),
        )
        assert chooser.await_args.kwargs["speaker_subject_id"] == "a"
        assert "此前的对话" in chooser.await_args.kwargs["recent_exchange"]
        assert texts[1] in chooser.await_args.args[0][:DECISION_TEXT_LIMIT]
        assert result.read_count == 2 and (await session.get(Message, second)).seen_at is not None


# ---------------------------------------------------------------- 决策结果


async def test_reply_marks_only_target_as_replied(logged_in: TestEnv) -> None:  # noqa: ARG001
    """决定回应时：批次里只有**最后一条**记 replied，其余记 ignored。

    回复针对的是最近那句（话题落点），不是把整批都算成"回过"。
    """
    window_id = await _group_window(logged_in, "回应群")
    ids = await _seed_unseen(window_id, ["第一句", "第二句", "第三句"])
    chooser = _Chooser(respond=True, reason="接一句")

    async with session_scope() as session:
        scheduler = GroupAttentionScheduler(session, actor_id=ACTOR)
        result = await scheduler.poll_window(window_id, chooser=chooser)

    assert result.decision == "replied"

    async with session_scope() as session:
        rows = (
            await session.execute(Message.__table__.select().where(Message.id.in_(ids)))
        ).all()
        by_id = {r.id: r for r in rows}
        assert by_id[ids[-1]].handled_as == "replied"
        for mid in ids[:-1]:
            assert by_id[mid].handled_as == "ignored"
        for mid in ids:
            assert by_id[mid].attention_state == "seen"


async def test_silence_marks_all_ignored(logged_in: TestEnv) -> None:  # noqa: ARG001
    window_id = await _group_window(logged_in, "沉默群")
    ids = await _seed_unseen(window_id, ["闲聊一", "闲聊二"])
    chooser = _Chooser(respond=False, reason="不值得接")

    async with session_scope() as session:
        scheduler = GroupAttentionScheduler(session, actor_id=ACTOR)
        result = await scheduler.poll_window(window_id, chooser=chooser)

    assert result.decision == "ignored"
    async with session_scope() as session:
        rows = (
            await session.execute(Message.__table__.select().where(Message.id.in_(ids)))
        ).all()
        assert all(r.handled_as == "ignored" for r in rows)
        assert all(r.attention_state == "seen" for r in rows)


# ---------------------------------------------------------------- 冷却


async def test_cooldown_blocks_second_call(logged_in: TestEnv) -> None:  # noqa: ARG001
    """冷却期内再次轮询**不调模型**。

    这是"聚焦加速不退化成逐条调用"的关键：轮询可以 8 秒一次，
    但决策受最小间隔（默认 15 秒）约束。
    """
    window_id = await _group_window(logged_in, "冷却群")
    await _seed_unseen(window_id, ["第一波"])
    chooser = _Chooser()

    now = datetime.now(UTC)
    async with session_scope() as session:
        scheduler = GroupAttentionScheduler(session, actor_id=ACTOR)
        first = await scheduler.poll_window(window_id, chooser=chooser, now=now)
    assert first.llm_calls == 1

    # 5 秒后又来一条（在冷却期内）
    await _seed_unseen(window_id, ["第二波"], start_seq=100)
    async with session_scope() as session:
        scheduler = GroupAttentionScheduler(session, actor_id=ACTOR)
        second = await scheduler.poll_window(
            window_id, chooser=chooser, now=now + timedelta(seconds=5)
        )
    assert second.decision == "skipped"
    assert second.llm_calls == 0
    assert len(chooser.calls) == 1, "冷却期内又调了一次模型"

    # 过了冷却期就能调
    async with session_scope() as session:
        scheduler = GroupAttentionScheduler(session, actor_id=ACTOR)
        third = await scheduler.poll_window(
            window_id, chooser=chooser, now=now + timedelta(seconds=60)
        )
    assert third.llm_calls == 1


async def test_shared_watch_reports_deadline_saved_for_first_message(logged_in: TestEnv) -> None:
    window_id = await _group_window(logged_in, "共同观察")
    first_id, second_id = await _seed_unseen(window_id, ["第一句", "下一句"])
    now = datetime.now(UTC)
    async with session_scope() as session:
        scheduler = GroupAttentionScheduler(session, actor_id=ACTOR)
        first = await session.get(Message, first_id)
        assert first is not None
        first.handled_reason = INTEREST_WATCH_REASON
        first_due = await scheduler.watch_interest(window_id, message_id=first_id, delay=5, now=now)
    async with session_scope() as session:
        scheduler = GroupAttentionScheduler(session, actor_id=ACTOR)
        second = await session.get(Message, second_id)
        assert second is not None
        second.handled_reason = INTEREST_WATCH_REASON
        second_due = await scheduler.watch_interest(
            window_id, message_id=second_id, delay=5, now=now + timedelta(seconds=2),
        )
    async with session_scope() as session:
        cursor = await session.get(AttentionCursorRow, window_id)
        assert cursor is not None
        assert first_due == second_due == cursor.next_due_at == now + timedelta(seconds=5)


# ---------------------------------------------------------------- 批量文本


def test_batch_text_keeps_head_and_tail() -> None:
    """超长批次保留**首 2 + 末 12**。

    只留尾部会丢掉"最早说的重要事实"——`_rollup_summary` 已经踩过这个坑。
    """
    texts = [f"第{i}句" for i in range(30)]
    out = build_batch_text(texts)
    assert "第0句" in out, "最早的内容被丢了"
    assert "第1句" in out
    assert "第29句" in out
    assert "中间还有" in out
    assert "第15句" not in out, "中间的不该全塞进去"


def test_batch_text_short_batch_passes_through() -> None:
    assert build_batch_text(["a", "b"]) == "a\nb"
    assert build_batch_text(["  ", ""]) == ""


# ---------------------------------------------------------------- 聚焦


async def test_focus_makes_polling_faster(logged_in: TestEnv) -> None:  # noqa: ARG001
    """在看的群，下次轮询时间更近。"""
    window_id = await _group_window(logged_in, "聚焦群")
    now = datetime.now(UTC)

    async with session_scope() as session:
        scheduler = GroupAttentionScheduler(
            session, actor_id=ACTOR, base_interval=30, focus_interval=8
        )
        await scheduler.poll_window(window_id, chooser=_Chooser(), now=now)
        from ling.infra.models import AttentionCursorRow

        row = await session.get(AttentionCursorRow, window_id)
        assert row is not None
        from ling.domains.attention.service import JITTER_SPAN_SECONDS

        base_gap = (row.next_due_at - now).total_seconds()
        # 30 秒基础间隔 + 0..JITTER_SPAN 的固定抖动（去同拍用）
        assert 30 <= base_gap <= 30 + JITTER_SPAN_SECONDS, (
            f"未聚焦时应约 30~{30 + JITTER_SPAN_SECONDS} 秒，实际 {base_gap}"
        )

        await scheduler.focus(window_id, now=now)
        await scheduler.poll_window(window_id, chooser=_Chooser(), now=now + timedelta(minutes=1))
        row = await session.get(AttentionCursorRow, window_id)
        await session.refresh(row)
        focus_gap = (row.next_due_at - (now + timedelta(minutes=1))).total_seconds()
        assert 8 <= focus_gap <= 8 + JITTER_SPAN_SECONDS, (
            f"聚焦时应约 8~{8 + JITTER_SPAN_SECONDS} 秒，实际 {focus_gap}"
        )


# ---------------------------------------------------------------- 防刷屏上限


async def _add_actor_messages(window_id: str, n: int) -> None:
    """往窗口里塞 n 条她自己的发言（5 分钟内）。"""
    async with session_scope() as session:
        for i in range(n):
            session.add(
                Message(
                    id=f"msg_actor_{window_id[-6:]}_{i}",
                    window_id=window_id,
                    role="actor",
                    text="她说过的话",
                    sequence=80000 + i,
                    state="completed",
                )
            )


async def test_recent_actor_turns_counts_actor_messages(logged_in: TestEnv) -> None:  # noqa: ARG001
    from ling.domains.attention.service import recent_actor_turns

    window_id = await _group_window(logged_in, "计数群")
    async with session_scope() as session:
        assert await recent_actor_turns(session, window_id) == 0
    await _add_actor_messages(window_id, 3)
    async with session_scope() as session:
        assert await recent_actor_turns(session, window_id) == 3


async def test_polling_respects_group_budget(logged_in: TestEnv) -> None:  # noqa: ARG001
    """轮询路径**必须**守防刷屏上限。

    修之前 worker 里硬编码 `recent_actor_turns=0`，于是 L0 检查永远不触发——
    热门群她能每 15 秒回一次，正是这条上限要拦的事。
    """
    from types import SimpleNamespace

    from ling.domains.attention.service import make_group_chooser

    window_id = await _group_window(logged_in, "刷屏群")
    await _add_actor_messages(window_id, 3)  # 已经说了 3 次
    ids = await _seed_unseen(window_id, ["群里又有人说话了"])

    class _Cfg:
        async def effective(self):  # noqa: ANN202
            return SimpleNamespace(
                life=LifePolicy(),
                dialogue=SimpleNamespace(
                    group_turn_budget=3,
                    private_may_stay_silent=True,
                    group_mention_requires_reply=True,
                    rest_may_skip=True,
                )
            )

    class _Router:
        """模型说"要回"——但如果上限生效，它根本不该被问到。"""

        def __init__(self) -> None:
            self.calls = 0

        async def stream(self, config, *, profile, messages, **kw):  # noqa: ANN001, ANN003
            from ling.models.router import StreamOutcome
            from ling.ports.model import ModelChunk

            self.calls += 1
            payload = '{"respond": true, "reason": "想插话"}'
            yield ModelChunk(delta=payload), StreamOutcome()
            yield ModelChunk(done=True), StreamOutcome(text=payload)

    router = _Router()
    async with session_scope() as session:
        chooser = make_group_chooser(
            session=session,
            actor_id=ACTOR,
            window_id=window_id,
            router=router,
            config_reader=_Cfg(),
        )
        choice = await chooser("群里又有人说话了")
        result = await GroupAttentionScheduler(session, actor_id=ACTOR).poll_window(
            window_id, chooser=chooser,
        )
        assert result.observation()["read"] == "not_looked"
        assert (await session.get(Message, ids[0])).attention_state == "missed"

    assert choice.respond is False, "已达上限却仍然回应"
    assert "上限" in choice.reason, choice.reason
    assert router.calls == 0, "被 L0 挡住时不该浪费一次模型调用"


# ---------------------------------------------------------------- 跨群调度


async def test_expired_focus_and_mentions_cannot_jump_the_waiting_line(logged_in):
    now = datetime.now(UTC)
    ids = [await _group_window(logged_in, f"等候{i}") for i in range(5)]
    async with session_scope() as db:
        scheduler = GroupAttentionScheduler(db, actor_id=ACTOR)
        cursors = [
            await scheduler.ensure_cursor(wid, now=now - timedelta(minutes=5 - i))
            for i, wid in enumerate(ids)
        ]
        cursors[1].mention_deadline = now - timedelta(minutes=1)
        cursors[2].focused_until = now
        cursors[3].mention_deadline = now + timedelta(seconds=10)
        cursors[4].focused_until = now + timedelta(seconds=10)
        await db.flush()
        assert await scheduler.due_windows(now=now) == [ids[4], ids[3], *ids[:3]]


async def test_serial_group_poll_takes_a_fresh_lease_before_inference(logged_in):
    window = await _group_window(logged_in)
    await _seed_unseen(window, ["后来的一扇窗"])
    now = datetime.now(UTC)
    async with session_scope() as db:
        scheduler = GroupAttentionScheduler(db, actor_id=ACTOR)
        await scheduler.ensure_cursor(window, now=now)
        assert await scheduler.due_windows(now=now) == [window]
        await db.commit()
        started = now + timedelta(seconds=48)
        result = await scheduler.poll_window(
            window, chooser=_Chooser(), browse_current=True, now=started,
            request_lease=timedelta(seconds=210),
        )
        assert result.decision == "browse"
        assert result.browse_claim == started + timedelta(seconds=210)
    async with session_scope() as other:
        scheduler = GroupAttentionScheduler(other, actor_id=ACTOR)
        assert await scheduler.due_windows(now=started + timedelta(seconds=175)) == []
        assert await scheduler.due_windows(now=started + timedelta(seconds=211)) == [window]


async def test_new_mention_interrupts_background_claim_and_can_take_supplement(logged_in):
    from ling.domains.attention.service import AWAITING_MENTION

    window = await _group_window(logged_in)
    now = datetime.now(UTC)
    async with session_scope() as db:
        scheduler = GroupAttentionScheduler(db, actor_id=ACTOR)
        await scheduler.ensure_cursor(window, now=now)
        assert await scheduler.due_windows(now=now) == [window]
        await db.commit()
        mid, = await _seed_unseen(window, ["@我"])
        async with session_scope() as other:
            foreground = GroupAttentionScheduler(other, actor_id=ACTOR)
            message = await other.get(Message, mid)
            message.sender_subject_id = logged_in.subject_id
            message.handled_reason = AWAITING_MENTION
            await foreground.await_supplement(window, now=now)
            assert await foreground.claim_mention(
                window, logged_in.subject_id, selection_key="incoming", retry=False,
            ) == (mid,)
        assert (await scheduler.poll_window(window, chooser=_Chooser())).decision == "skipped"


async def test_focused_window_is_polled_first(logged_in: TestEnv) -> None:  # noqa: ARG001
    """正在看的群优先——她此刻就盯着它。"""
    from ling.domains.attention.service import GroupAttentionScheduler

    a = await _group_window(logged_in, "群A")
    b = await _group_window(logged_in, "群B")
    now = datetime.now(UTC)

    async with session_scope() as session:
        s = GroupAttentionScheduler(session, actor_id=ACTOR)
        # B 先到期，但 A 在聚焦
        await s.ensure_cursor(b, now=now - timedelta(minutes=5))
        await s.ensure_cursor(a, now=now)
        await s.focus(a, now=now)

    async with session_scope() as session:
        order = await GroupAttentionScheduler(session, actor_id=ACTOR).due_windows(now=now)
        assert a in order and b in order, order
        assert order.index(a) < order.index(b), f"聚焦的群没被优先：{order}"


async def test_mention_pending_beats_plain_unseen(logged_in: TestEnv) -> None:  # noqa: ARG001
    """有人在等回应的群优先于普通未读——@ 是有人叫她。"""
    from ling.domains.attention.service import GroupAttentionScheduler

    plain = await _group_window(logged_in, "普通群")
    mentioned = await _group_window(logged_in, "被叫群")
    now = datetime.now(UTC)

    async with session_scope() as session:
        s = GroupAttentionScheduler(session, actor_id=ACTOR)
        await s.ensure_cursor(plain, now=now - timedelta(minutes=5))
        await s.ensure_cursor(mentioned, now=now)
        await s.await_supplement(mentioned, now=now)

    # 注意：`await_supplement` 会把 next_due_at 推到 8 秒后（等补充），
    # 所以此刻它**本来就不该到期**。要查 now+10s 才看得到两者。
    later = now + timedelta(seconds=10)
    async with session_scope() as session:
        order = await GroupAttentionScheduler(session, actor_id=ACTOR).due_windows(now=later)
        assert mentioned in order and plain in order, order
        assert order.index(mentioned) < order.index(plain), (
            f"@ 待处理的群没被优先：{order}"
        )


async def test_jitter_is_deterministic_and_desyncs(logged_in: TestEnv) -> None:  # noqa: ARG001
    """抖动必须是**固定**的：同一窗口每次都一样，不同窗口不一样。

    用随机数会让"为什么先看这个群"变成不可复现的事。
    """
    from ling.domains.attention.service import JITTER_SPAN_SECONDS, _jitter_seconds

    windows = [await _group_window(logged_in, f"抖动群{i}") for i in range(6)]
    values = [_jitter_seconds(w) for w in windows]

    # 固定：再算一次结果一致
    assert [_jitter_seconds(w) for w in windows] == values
    # 有界
    assert all(0 <= v <= JITTER_SPAN_SECONDS for v in values)
    # 确实打散了（6 个窗口不该全同拍）
    assert len(set(values)) > 1, f"所有窗口抖动相同，等于没抖动：{values}"


async def test_windows_per_tick_is_capped(logged_in: TestEnv) -> None:  # noqa: ARG001
    """单次 tick 最多处理固定个窗口，防止一次串行打很多次模型。"""
    from ling.domains.attention.service import MAX_WINDOWS_PER_TICK, GroupAttentionScheduler

    now = datetime.now(UTC)
    for i in range(MAX_WINDOWS_PER_TICK + 3):
        w = await _group_window(logged_in, f"排队群{i}")
        async with session_scope() as session:
            await GroupAttentionScheduler(session, actor_id=ACTOR).ensure_cursor(w, now=now)

    async with session_scope() as session:
        got = await GroupAttentionScheduler(session, actor_id=ACTOR).due_windows(
            now=now, limit=999
        )
    assert len(got) <= MAX_WINDOWS_PER_TICK


# ---------------------------------------------------------------- 错过（时效）


async def _seed_unseen_aged(window_id: str, texts: list[str], *, minutes_ago: int,
                            start_seq: int = 500) -> list[str]:
    """写一批**指定年龄**的未读消息。"""
    from datetime import timedelta as _td

    ids: list[str] = []
    created = datetime.now(UTC) - _td(minutes=minutes_ago)
    async with session_scope() as session:
        for i, text in enumerate(texts):
            mid = f"msg_aged_{window_id[-6:]}_{start_seq + i}"
            session.add(
                Message(
                    id=mid, window_id=window_id, role="user", text=text,
                    sequence=start_seq + i, state="completed",
                    attention_state="unseen", created_at=created,
                )
            )
            ids.append(mid)
    return ids


async def test_stale_messages_are_missed_not_answered(logged_in: TestEnv) -> None:  # noqa: ARG001
    """过了时效就不再去回，标成**错过**，且不花模型调用。

    她忙了一下午，不该现在去回那条 5 小时前的"下午三点开会"。
    晚到的回复比没有回复更像故障。
    """
    from ling.domains.attention.service import RELEVANCE_TTL_MINUTES

    window_id = await _group_window(logged_in, "过时群")
    ids = await _seed_unseen_aged(
        window_id, ["下午三点开会", "别忘了"],
        minutes_ago=RELEVANCE_TTL_MINUTES + 30,
    )
    chooser = _Chooser(respond=True, reason="想接话")

    async with session_scope() as session:
        scheduler = GroupAttentionScheduler(session, actor_id=ACTOR)
        result = await scheduler.poll_window(window_id, chooser=chooser)

    assert result.decision == "missed", result
    assert result.llm_calls == 0, "过期的消息不该花模型调用"
    assert chooser.calls == [], "过期的消息不该进模型"

    async with session_scope() as session:
        rows = (
            await session.execute(Message.__table__.select().where(Message.id.in_(ids)))
        ).all()
        assert all(r.attention_state == "missed" for r in rows), "应标成 missed"
        assert all(r.handled_as == "missed" for r in rows)


async def test_only_fresh_messages_reach_the_model(logged_in: TestEnv) -> None:  # noqa: ARG001
    """过期的丢掉，新鲜的照常判断——不能因为混着就整批放弃。"""
    from ling.domains.attention.service import RELEVANCE_TTL_MINUTES

    window_id = await _group_window(logged_in, "混合群")
    await _seed_unseen_aged(
        window_id, ["很久以前的话"], minutes_ago=RELEVANCE_TTL_MINUTES + 60,
        start_seq=600,
    )
    await _seed_unseen_aged(window_id, ["刚刚说的话"], minutes_ago=1, start_seq=700)
    chooser = _Chooser(respond=False, reason="看看")

    async with session_scope() as session:
        scheduler = GroupAttentionScheduler(session, actor_id=ACTOR)
        result = await scheduler.poll_window(window_id, chooser=chooser)

    assert result.decision == "ignored", result
    assert result.llm_calls == 1
    assert chooser.calls and "刚刚说的话" in chooser.calls[0]
    assert "很久以前的话" not in chooser.calls[0], "过期内容进了模型"


async def test_missing_timestamp_is_treated_as_fresh(logged_in: TestEnv) -> None:  # noqa: ARG001
    """读不到时间戳就**当作新鲜**。

    宁可多看一眼，也不要因为读不到时间戳就把消息判成错过——
    那等于静默吞掉她的消息，而用户明确要求"紧急/重要不能被静默吞掉"。
    """
    window_id = await _group_window(logged_in, "无时间戳群")
    await _seed_unseen(window_id, ["没有时间戳的消息"])
    # 把 created_at 清成 NULL 不可行（非空约束），改为验证 _split_stale
    from ling.domains.attention.service import GroupAttentionScheduler

    class _NoTs:
        message_id = "m"
        sequence = 1
        created_at = None

    async with session_scope() as session:
        s = GroupAttentionScheduler(session, actor_id=ACTOR)
        fresh, stale = s._split_stale([_NoTs()], datetime.now(UTC))  # noqa: SLF001
    assert len(fresh) == 1 and not stale


# ---------------------------------------------------------------- 群里的"谁说的"


async def test_group_batch_labels_who_said_what(logged_in: TestEnv) -> None:
    """群里的一批消息要标上是谁说的。

    群窗口是多个人的。不标发言人，她只能看到一堆没主的话——
    既没法回指（"你刚才问的"），也没法按人分亲疏。
    """
    from ling.infra.db import session_scope
    from ling.infra.models import Subject

    window_id = await _group_window(logged_in, "带发言人")
    async with session_scope() as session:
        for sid, name in (("subj_poll_a", "小明"), ("subj_poll_b", "小红")):
            if await session.get(Subject, sid) is None:
                session.add(Subject(id=sid, display_name=name, trust_level="known"))

    await _seed_unseen(
        window_id,
        ["今天好累", "我也是"],
        senders=["subj_poll_a", "subj_poll_b"],
    )
    chooser = _Chooser()
    async with session_scope() as session:
        await GroupAttentionScheduler(session, actor_id=ACTOR).poll_window(
            window_id, chooser=chooser
        )

    assert chooser.calls, "没问模型"
    batch = chooser.calls[0]
    assert "小明：" in batch, f"没标发言人：{batch!r}"
    assert "小红：" in batch, f"没标发言人：{batch!r}"


async def test_group_decision_uses_latest_speaker(logged_in: TestEnv) -> None:
    """「要不要接」看的是**最近开口的那个人**，不是群窗口的 subject。

    群窗口的 subject 是主人（这个群属于谁），拿它当"对谁"是错误归属。
    """
    from ling.infra.db import session_scope
    from ling.infra.models import Subject

    window_id = await _group_window(logged_in, "最近发言人")
    async with session_scope() as session:
        for sid, name in (("subj_poll_c", "甲"), ("subj_poll_d", "乙")):
            if await session.get(Subject, sid) is None:
                session.add(Subject(id=sid, display_name=name, trust_level="known"))

    await _seed_unseen(
        window_id,
        ["我先说", "我后说"],
        senders=["subj_poll_c", "subj_poll_d"],
    )
    chooser = _Chooser()
    async with session_scope() as session:
        await GroupAttentionScheduler(session, actor_id=ACTOR).poll_window(
            window_id, chooser=chooser
        )

    assert chooser.speakers, "决策没收到发言人"
    assert chooser.speakers[0] == "subj_poll_d", (
        f"用的是 {chooser.speakers[0]}，应该是最新说话的人"
    )


async def test_group_choice_does_not_import_familiarity_from_elsewhere(logged_in: TestEnv) -> None:
    """本群没有可用认识时，不从群外关系推断熟悉程度。正例见 test_relationship_revisions。"""
    import json as _json

    from ling.domains.attention.service import make_group_chooser
    from ling.domains.relationship.service import RelationshipService
    from ling.infra.db import session_scope
    from ling.infra.models import Subject
    from ling.infra.security import SecretBox
    from ling.settings.service import ConfigService

    window_id = await _group_window(logged_in, "关系进群聊")
    async with session_scope() as session:
        if await session.get(Subject, "subj_poll_e") is None:
            session.add(Subject(id="subj_poll_e", display_name="熟人", trust_level="known"))
        await session.flush()
        rel = RelationshipService(session, actor_id=ACTOR)
        state = await rel.state("subj_poll_e")
        state.familiarity = 0.9

    captured: dict = {}

    class _Router:
        async def stream(self, config, *, profile, messages, **kw):  # noqa: ANN001, ANN003, ARG002
            from ling.models.router import StreamOutcome
            from ling.ports.model import ModelChunk

            captured["prompt"] = "\n".join(m.content for m in messages)
            payload = _json.dumps({"respond": False, "reason": "先忙"})
            yield ModelChunk(delta=payload), StreamOutcome()
            yield ModelChunk(done=True), StreamOutcome(text=payload)

    settings = logged_in.settings

    async with session_scope() as session:
        cfg = ConfigService(
            session, SecretBox(settings), test_mode_default=settings.test_mode,
            persona_id=settings.persona_id,
        )
        chooser = make_group_chooser(
            session=session, actor_id=ACTOR, window_id=window_id,
            router=_Router(), config_reader=cfg, persona_id=settings.persona_id,
        )
        await chooser("熟人：在吗", speaker_subject_id="subj_poll_e")

    prompt = captured.get("prompt", "")
    assert "熟人：在吗" in prompt and "群聊" in prompt
    assert "我和这个人的关系" not in prompt and "对这个人比较熟悉" not in prompt
    assert "我上次的主观看法" not in prompt


@pytest.mark.parametrize("selected_index", [0, None])
async def test_focused_poll_does_not_use_tail_speaker_or_unlicensed_context(logged_in, selected_index):
    from sqlalchemy import update

    from ling.domains.attention.focused import FOCUSED_PENDING, FocusedChoice

    window_id = await _group_window(logged_in, "并行话题")
    ids = await _seed_unseen(
        window_id, ["地点关了", "旁听内容不能供选择", "今晚开黑"], senders=["甲", "乙", "丙"],
    )
    async with session_scope() as session:
        await session.execute(update(Message).where(Message.id.in_([ids[0], ids[2]])).values(
            handled_reason=FOCUSED_PENDING,
        ))

    async def choose(candidates, names):
        assert [m.message_id for m in candidates] == [ids[0], ids[2]]
        return FocusedChoice("speak", ids[0] if selected_index is not None else ids[1])

    async with session_scope() as session:
        result = await GroupAttentionScheduler(session, actor_id=ACTOR).poll_window(
            window_id, chooser=_Chooser(respond=True), focused_chooser=choose,
        )
        messages = [await session.get(Message, ident) for ident in ids]
        assert messages[1].attention_state == "unseen"
        assert messages[0].attention_state == "seen"
        assert messages[2].attention_state == "seen"

    if selected_index is None:
        assert result.target_message_id is None
        assert result.speaker_subject_id is None
        assert result.decision == "ignored"
    else:
        assert result.target_message_id == ids[0]
        assert result.speaker_subject_id == "甲"
        assert "地点关了" in result.batch_text
        assert "旁听内容不能供选择" not in result.batch_text
        assert result.read_message_ids == (ids[0], ids[2])


async def test_focus_not_looking_then_watches_only_once(logged_in):
    from sqlalchemy import update

    from ling.domains.attention.focused import FOCUSED_PENDING, FocusedChoice, FocusedReadiness

    now = datetime.now(UTC)
    window_id = await _group_window(logged_in, "不抢话")
    ids = await _seed_unseen(window_id, ["图还没说完"], senders=["甲"])
    async with session_scope() as session:
        await session.execute(update(Message).where(Message.id == ids[0]).values(
            handled_reason=FOCUSED_PENDING,
        ))

    calls = []

    async def watch(candidates, names):
        calls.append(tuple(m.message_id for m in candidates))
        return FocusedChoice("watch", reason="short_watch")

    async def busy(moment):
        return FocusedReadiness(False, "actor_unavailable", "focus", "low")

    async with session_scope() as session:
        scheduler = GroupAttentionScheduler(session, actor_id=ACTOR)
        missed = await scheduler.poll_window(
            window_id, chooser=_Chooser(), focused_chooser=watch, focused_readiness=busy, now=now,
        )
        assert missed.observation()["read"] == "not_looked"
        assert missed.llm_calls == 0
        assert calls == []
        row = await session.get(Message, ids[0])
        assert row.attention_state == "unseen" and row.seen_at is None

        watching = await scheduler.poll_window(
            window_id, chooser=_Chooser(), focused_chooser=watch, now=now + timedelta(seconds=30),
        )
        assert watching.focused_action == "watch"
        assert watching.observation()["read"] == "looked"
        assert row.attention_state == "unseen"  # 保留短时复查
        assert row.seen_at is not None  # 已经看过

        later = await scheduler.poll_window(
            window_id, chooser=_Chooser(), focused_chooser=watch, now=now + timedelta(seconds=46),
        )
        assert later.focused_action == "pass"
        assert (await session.get(Message, ids[0])).attention_state == "seen"
        assert calls == [(ids[0],), (ids[0],)]


async def test_focused_react_owns_exactly_the_chosen_source(logged_in):
    from sqlalchemy import update

    from ling.domains.attention.focused import FOCUSED_PENDING, FOCUSED_PICKED, FocusedChoice

    window_id = await _group_window(logged_in, "表情也有对象")
    ids = await _seed_unseen(window_id, ["第一句", "第二句"], senders=["甲", "乙"])
    async with session_scope() as session:
        await session.execute(update(Message).where(Message.id.in_(ids)).values(
            handled_reason=FOCUSED_PENDING,
        ))

    async def react(candidates, names):
        return FocusedChoice("react", candidates[0].message_id)

    async with session_scope() as session:
        result = await GroupAttentionScheduler(session, actor_id=ACTOR).poll_window(
            window_id, chooser=_Chooser(), focused_chooser=react,
        )
        assert result.target_message_id == ids[0]
        assert result.speaker_subject_id == "甲"
        assert result.read_message_ids == tuple(ids)
        assert result.observation()["action"] == "react"
        assert result.observation()["delivery"] == "not_attempted"
        assert (await session.get(Message, ids[0])).handled_reason == FOCUSED_PICKED


@pytest.mark.parametrize("cooldown", [False, True])
async def test_completed_poll_uses_its_next_due_not_the_old_lease(logged_in, cooldown):
    window_id = await _group_window(logged_in)
    now = datetime.now(UTC)
    chooser = _Chooser()
    if cooldown:
        await _seed_unseen(window_id, ["还没读的消息"])
    async with session_scope() as session:
        scheduler = GroupAttentionScheduler(session, actor_id=ACTOR)
        cursor = await scheduler.ensure_cursor(window_id, now=now)
        cursor.focused_until = now + timedelta(minutes=5)
        if cooldown:
            cursor.last_call_at = now - timedelta(seconds=5)
        await session.flush()
        assert await scheduler.due_windows(now=now) == [window_id]
        assert cursor.lease_until is not None
        result = await scheduler.poll_window(window_id, chooser=chooser, now=now)
        assert result.decision == ("skipped" if cooldown else "empty")
        assert not chooser.calls
        due = cursor.next_due_at
        assert now < due < now + timedelta(seconds=60)
    if not cooldown:
        await _seed_unseen(window_id, ["后来才到的消息"])
    async with session_scope() as session:
        scheduler = GroupAttentionScheduler(session, actor_id=ACTOR)
        assert not await scheduler.due_windows(now=due - timedelta(microseconds=1))
        assert await scheduler.due_windows(now=due) == [window_id]
        await scheduler.poll_window(window_id, chooser=chooser, now=due)
        assert len(chooser.calls) == 1


async def test_stale_claim_cannot_release_a_new_claim(logged_in):
    window_id = await _group_window(logged_in)
    now = datetime.now(UTC)
    async with session_scope() as first:
        old = GroupAttentionScheduler(first, actor_id=ACTOR)
        await old.ensure_cursor(window_id, now=now)
        assert await old.due_windows(now=now) == [window_id]
        await first.commit()
        later = now + timedelta(seconds=61)
        async with session_scope() as second:
            new = GroupAttentionScheduler(second, actor_id=ACTOR)
            assert await new.due_windows(now=later) == [window_id]
        await _seed_unseen(window_id, ["新的认领者才能处理"])
        chooser = _Chooser()
        result = await old.poll_window(window_id, chooser=chooser, now=later)
        assert result.decision == "skipped"
        assert not chooser.calls
        assert (await first.get(AttentionCursorRow, window_id)).lease_until > later


@pytest.mark.parametrize("still_changing", [False, True])
async def test_fresh_scene_can_reverse_an_answer_only_once(logged_in, still_changing):
    from ling.domains.attention.service import make_group_chooser
    from ling.models.router import StreamOutcome
    from ling.ports.config import EffectiveConfig
    from ling.ports.model import ModelChunk
    from ling.settings.window_policy import FixedConfigReader

    async with session_scope() as db:
        conversation = ConversationService(db)
        group = await conversation.create_window(subject_id=logged_in.subject_id, channel="qqbot")
        group.visibility = "group_scope"
        window = group.id
        # 这条旧消息不进判断，但在角色打开群之前仍计入角标。
        missed = await conversation.add_message(window, role="user", text="错过的旧消息", attention_state="missed")
    ids = await _seed_unseen(window, ["风扇怎么选"], start_seq=2)
    assert (await logged_in.client.get(f"/v1/sessions/{window}")).json()["unread_count"] == 2
    requests = []

    class Router:
        async def stream(self, config, *, messages, **options):
            requests.append(messages[-1].content)
            if len(requests) == 1:
                ids.extend(await _seed_unseen(window, ["已经买好了"], start_seq=3))
                text = '{"respond":true,"action":"speak"}'
            else:
                if still_changing:
                    ids.extend(await _seed_unseen(window, ["现在换了新问题"], start_seq=4))
                text = '{"respond":false,"action":"leave"}'
            yield ModelChunk(delta=text), StreamOutcome()
            yield ModelChunk(done=True, finish_reason="stop"), StreamOutcome()

    async with session_scope() as db:
        chooser = make_group_chooser(
            session=db, actor_id=ACTOR, window_id=window, router=Router(),
            config_reader=FixedConfigReader(EffectiveConfig(revision=1)), persona_id=logged_in.settings.persona_id,
        )
        scheduler = GroupAttentionScheduler(db, actor_id=ACTOR)
        await scheduler.ensure_cursor(window)
        assert window in await scheduler.due_windows()
        result = await scheduler.poll_window(window, chooser=chooser)
        assert len(requests) == result.llm_calls == 2
        assert "已经买好了" not in requests[0] and "已经买好了" in requests[1]
        assert all("错过的旧消息" not in text and "现在换了新问题" not in text for text in requests)
        assert result.target_message_id is None
        assert result.diagnostic_reason == ("group_scene_changed" if still_changing else "group_leave")
    async with session_scope() as db:
        for mid in ids[:2]:
            row = await db.get(Message, mid)
            assert row.seen_at and row.attention_state == ("unseen" if still_changing else "seen")
        if still_changing:
            assert (await db.get(Message, ids[2])).seen_at is None
        assert (await db.get(Message, missed.message_id)).seen_at is None
        assert (await db.get(Window, window)).actor_read_sequence == (await db.get(Message, ids[1])).sequence
    assert (await logged_in.client.get(f"/v1/sessions/{window}")).json()["unread_count"] == int(still_changing)
