"""End-to-end unit tests for W-B (inbound_intake + autonomy) & W-E (outbox + proactive/dispatch) wiring."""

from __future__ import annotations

from dataclasses import replace
from datetime import UTC, datetime
from pathlib import Path
from types import SimpleNamespace

import pytest

from ling.domains.proactive.dispatch import (
    guard_proactive_pre_send,
    settle_proactive_ledger_attempt,
)
from ling.kernel.autonomy import (
    SILENCE_MARKER,
    AirGuard,
    AutonomyTurnService,
    GroupTargetSignals,
    ModelStatus,
    resolve_reply_silence,
)
from ling.kernel.cadence import (
    GENTLE_DELAY_MAX_MS,
    GENTLE_DELAY_MIN_MS,
    MAX_CHUNKS,
    MAX_TOTAL_DELAY_MS,
    REALISTIC_DELAY_MIN_MS,
)
from ling.kernel.decision import DecisionContext
from ling.kernel.idempotent_delivery import DeliveryLedgerStore, PreSendAuthSnapshot
from ling.kernel.inbound_aggregator import InboundTurnItem
from ling.kernel.inbound_intake import (
    envelope_to_inbound_item,
    prepare_aggregated_inbound,
)
from ling.kernel.outbox import (
    DELIVERY_LEDGER_FILENAME,
    prepare_reliable_outbound_plan,
    settle_reliable_outbound_attempt,
)

# ---------------------------------------------------------------------------
# W-B: inbound_intake (reverse wake + multi-bubble merge + image preservation)
# ---------------------------------------------------------------------------


class TestInboundIntakeWiring:
    def test_reverse_wake_recovers_prior_text_and_images_on_bare_at(self) -> None:
        prior = InboundTurnItem(
            text="帮我看看这张图怎么配文",
            image_urls=("https://example.com/a.png", "https://example.com/b.png"),
            timestamp_ms=10_000,
            sender_id="user_1",
            message_id="m1",
        )
        bare_at = InboundTurnItem(
            text="@小灵",
            image_urls=(),
            timestamp_ms=18_000,
            sender_id="user_1",
            message_id="m2",
            is_bare_at=True,
        )

        batch = prepare_aggregated_inbound(
            [bare_at],
            recent_unconsumed=[prior],
            max_gap_ms=30_000,
        )
        assert batch.reverse_woke is True
        assert batch.fallback_used is False
        assert batch.merged.text == "帮我看看这张图怎么配文"
        assert batch.merged.image_urls == (
            "https://example.com/a.png",
            "https://example.com/b.png",
        )
        assert batch.merged.message_ids == ("m2",)

        # 反例：不同发送者或超出时间窗时不误唤醒
        other_sender = InboundTurnItem(
            text="@小灵",
            timestamp_ms=18_000,
            sender_id="user_2",
            message_id="m3",
            is_bare_at=True,
        )
        batch_other = prepare_aggregated_inbound(
            [other_sender],
            recent_unconsumed=[prior],
            max_gap_ms=30_000,
        )
        assert batch_other.reverse_woke is False
        assert batch_other.merged.image_urls == ()

        too_late = InboundTurnItem(
            text="@小灵",
            timestamp_ms=50_000,
            sender_id="user_1",
            message_id="m4",
            is_bare_at=True,
        )
        batch_late = prepare_aggregated_inbound(
            [too_late],
            recent_unconsumed=[prior],
            max_gap_ms=30_000,
        )
        assert batch_late.reverse_woke is False
        assert batch_late.merged.image_urls == ()

    def test_merge_preserves_all_image_urls_in_append_and_replace_modes(self) -> None:
        first = InboundTurnItem(
            text="这是第一张",
            image_urls=("https://example.com/1.png", "https://example.com/shared.png"),
            timestamp_ms=100,
            sender_id="u1",
            message_id="m1",
        )
        second = InboundTurnItem(
            text="还有第二张，帮我挑一张",
            image_urls=("https://example.com/shared.png", "https://example.com/2.png"),
            timestamp_ms=250,
            sender_id="u1",
            message_id="m2",
        )

        appended = prepare_aggregated_inbound([first, second], mode="append")
        assert appended.merged.text == "这是第一张\n还有第二张，帮我挑一张"
        assert appended.merged.image_urls == (
            "https://example.com/1.png",
            "https://example.com/shared.png",
            "https://example.com/2.png",
        )
        assert appended.steering == "same_task"
        assert appended.fallback_used is False

        replaced = prepare_aggregated_inbound([first, second], mode="replace")
        assert replaced.merged.text == "还有第二张，帮我挑一张"
        assert replaced.merged.image_urls == (
            "https://example.com/1.png",
            "https://example.com/shared.png",
            "https://example.com/2.png",
        )

    def test_envelope_to_inbound_item_and_fail_safe_fallback(self) -> None:
        env = SimpleNamespace(
            parts=[
                SimpleNamespace(modality=SimpleNamespace(value="text"), text="看这张猫猫", media_ref=None),
                SimpleNamespace(
                    modality=SimpleNamespace(value="image"),
                    text=None,
                    media_ref="https://example.com/cat.png",
                ),
            ],
            media_refs=["https://example.com/cat.png", "https://example.com/extra.png"],
            occurred_at=datetime(2026, 11, 30, 2, 0, 0, tzinfo=UTC),
            account_ref="qq:100200300",
            external_event_id="evt_99",
        )
        item = envelope_to_inbound_item(env)  # type: ignore[arg-type]
        assert item.text == "看这张猫猫"
        assert item.image_urls == ("https://example.com/cat.png", "https://example.com/extra.png")
        assert item.sender_id == "qq:100200300"
        assert item.message_id == "evt_99"
        assert item.timestamp_ms > 0

        # 空输入或非法 mode 时 fail-safe 不抛错
        empty_batch = prepare_aggregated_inbound([])
        assert empty_batch.fallback_used is True
        assert empty_batch.merged.count == 0

        bad_mode = prepare_aggregated_inbound([item], mode="invalid_mode")  # type: ignore[arg-type]
        assert bad_mode.fallback_used is True
        assert bad_mode.merged.text == "看这张猫猫"
        assert bad_mode.merged.image_urls == (
            "https://example.com/cat.png",
            "https://example.com/extra.png",
        )


# ---------------------------------------------------------------------------
# W-B: autonomy (AirGuard loop break, to_other suppression, <SILENCE/>)
# ---------------------------------------------------------------------------


class TestAutonomyRuntimeWiring:
    @pytest.mark.asyncio
    async def test_air_guard_breaks_polite_closure_and_bot_ping_pong(self) -> None:
        guard = AirGuard(closure_turns=2, bot_run_limit=3)
        service = AutonomyTurnService(air_guard=guard)
        private_ctx = DecisionContext(is_group=False, mentioned=False)

        c1 = await service.choose(
            private_ctx,
            text="晚安",
            window_id="win_priv",
            speaker_id="user_1",
            is_bot_speaker=False,
            timestamp_ms=1000,
        )
        assert c1.respond is True

        # 记录 Bot 自己回的一句告别
        assert guard.observe(
            "win_priv", "你也早点睡", speaker_id="actor_ling", is_bot=True, timestamp_ms=2000
        ).allow

        # 第 3 轮客套应答：客套收尾按人设来（2026-11-30 需求变更），守卫只给
        # 决策一条处境事实、不再硬停；这里没有模型参与，按既有规则照常回。
        # 人设决策路径的断言见 test_air_guard_bridge_wiring.py。
        c3 = await service.choose(
            private_ctx,
            text="好的",
            window_id="win_priv",
            speaker_id="user_1",
            is_bot_speaker=False,
            timestamp_ms=3000,
        )
        assert c3.respond is True
        assert c3.skip_code != "polite_closure_loop"

        # 多 Bot 互聊熔断（独立窗口）
        group_ctx = DecisionContext(is_group=True, mentioned=True)
        for idx in range(3):
            who = "bot_a" if idx % 2 == 0 else "bot_b"
            assert guard.observe(
                "win_grp", f"观点{idx}", speaker_id=who, is_bot=True, timestamp_ms=10_000 + idx * 1000
            ).allow

        blocked = await service.choose(
            group_ctx,
            text="我也同意这个观点",
            window_id="win_grp",
            speaker_id="bot_b",
            is_bot_speaker=True,
            timestamp_ms=14_000,
        )
        assert blocked.respond is False
        assert blocked.skip_code == "bot_ping_pong"
        assert blocked.model_status is ModelStatus.not_asked

    @pytest.mark.asyncio
    async def test_group_target_to_other_suppressed_unless_addressed(self) -> None:
        service = AutonomyTurnService()
        signals = GroupTargetSignals(is_reply_to_other=True, mentions_other_name=True)
        text = "小红你明天去吗"
        unaddressed_ctx = DecisionContext(is_group=True, mentioned=False, explicitly_asked=False)
        suppressed = await service.choose(
            unaddressed_ctx, text=text, group_target_signals=signals,
        )
        assert suppressed.respond is False
        assert suppressed.skip_code == "group_target_to_other"
        assert suppressed.model_status is ModelStatus.not_asked

        # 只改变平台的 @ 信号。此时应放行到决策阶段，未绑定模型也不能代答。
        unbound = await service.choose(
            unaddressed_ctx, text=text, group_target_signals=replace(signals, is_at_bot=True),
        )
        assert unbound.skip_code != "group_target_to_other"
        assert unbound.model_status is ModelStatus.unbound
        assert unbound.respond is False and unbound.hard is False

    @pytest.mark.asyncio
    @pytest.mark.parametrize("addressed", [False, True])
    @pytest.mark.parametrize("respond", [False, True])
    async def test_group_target_informs_model_choice(self, addressed: bool, respond: bool) -> None:
        from tests.unit.test_air_guard_bridge_wiring import _Config, _DecisionModel

        model = _DecisionModel(respond=respond)
        choice = await AutonomyTurnService(
            router=model, config_reader=_Config(private_may_stay_silent=True),
        ).choose(
            DecisionContext(is_group=True, mentioned=addressed, explicitly_asked=addressed),
            text="你怎么看",
            group_target_signals=GroupTargetSignals(
                is_at_bot=addressed,
                is_reply_to_other=True,
                mentions_other_name=True,
            ),
        )
        prompt, = model.prompts
        assert ("是否被点名：是" in prompt) is addressed
        assert ("明确的其他对象" in prompt) is not addressed
        assert choice.model_status is ModelStatus.ok and choice.hard is False
        assert choice.respond is respond
        assert choice.skip_code == ("model_replied" if respond else "model_chose_silence")

    def test_explicit_silence_resolution(self) -> None:
        pure = resolve_reply_silence(f"  {SILENCE_MARKER}\n")
        assert pure.should_suppress is True
        assert pure.cleaned_text == ""
        assert pure.reason == "explicit_silence"

        mixed = resolve_reply_silence(f"晚点再聊吧{SILENCE_MARKER}")
        assert mixed.should_suppress is False
        assert mixed.cleaned_text == "晚点再聊吧"
        assert mixed.reason == "ok"


# ---------------------------------------------------------------------------
# W-E: outbox (pre-send auth + idempotent delivery ledger + quote-safe cadence)
# ---------------------------------------------------------------------------


class TestOutboxReliableDeliveryWiring:
    @pytest.mark.parametrize(
        ("snapshot", "expected_reason"),
        [
            (PreSendAuthSnapshot(message_withdrawn=True), "message_withdrawn"),
            (PreSendAuthSnapshot(connection_alive=False), "connection_lost"),
            (
                PreSendAuthSnapshot(
                    expected_persona_id="persona_a",
                    current_persona_id="persona_b",
                ),
                "persona_drift",
            ),
            (
                PreSendAuthSnapshot(
                    expected_window_id="win_1",
                    current_window_id="win_2",
                ),
                "window_drift",
            ),
        ],
    )
    def test_pre_send_auth_aborts_without_burning_ledger_key(
        self,
        tmp_path: Path,
        snapshot: PreSendAuthSnapshot,
        expected_reason: str,
    ) -> None:
        ledger = DeliveryLedgerStore(tmp_path / DELIVERY_LEDGER_FILENAME)
        plan = prepare_reliable_outbound_plan(
            delivery_key="reply:abort_case",
            text="本来要发的消息！还有第二句呢。",
            channel="qqbot",
            auth_snapshot=snapshot,
            ledger=ledger,
        )
        assert plan.allowed is False
        assert plan.reason == expected_reason
        assert plan.chunks == ()
        assert plan.ledger_claimed is False

        # 被授权前检拦下后不应污染账本键，恢复正常快照仍可认领
        ok_plan = prepare_reliable_outbound_plan(
            delivery_key="reply:abort_case",
            text="恢复正常后发送的消息！",
            channel="web",
            auth_snapshot=PreSendAuthSnapshot(),
            ledger=ledger,
        )
        assert ok_plan.allowed is True
        assert ok_plan.ledger_claimed is True

    def test_unknown_timeout_never_replays_while_retryable_can_retry(self, tmp_path: Path) -> None:
        ledger_path = tmp_path / DELIVERY_LEDGER_FILENAME
        ledger = DeliveryLedgerStore(ledger_path)

        # 1. 首次认领并标记 unknown_timeout -> 跨实例重开后绝不重放
        first = prepare_reliable_outbound_plan(
            delivery_key="reply:timeout_1",
            text="第一句消息！第二句消息。",
            channel="onebot",
            ledger=ledger,
        )
        assert first.allowed is True
        assert first.ledger_claimed is True

        settle_reliable_outbound_attempt(
            ledger,
            delivery_key="reply:timeout_1",
            outcome="unknown_timeout",
            reason="socket_read_timeout",
        )

        reopened = DeliveryLedgerStore(ledger_path)
        replay = prepare_reliable_outbound_plan(
            delivery_key="reply:timeout_1",
            text="第一句消息！第二句消息。",
            channel="onebot",
            ledger=reopened,
        )
        assert replay.allowed is False
        assert replay.reason == "unknown_timeout"
        assert replay.chunks == ()
        assert replay.ledger_claimed is False

        # 2. failed_retryable 允许重试，mark_sent 后禁止重放
        retry_plan = prepare_reliable_outbound_plan(
            delivery_key="reply:retry_1",
            text="重新试一次。",
            channel="onebot",
            ledger=reopened,
        )
        assert retry_plan.allowed is True
        settle_reliable_outbound_attempt(
            reopened,
            delivery_key="reply:retry_1",
            outcome="failed_retryable",
            reason="connect_refused",
        )

        second_try = prepare_reliable_outbound_plan(
            delivery_key="reply:retry_1",
            text="重新试一次。",
            channel="onebot",
            ledger=reopened,
        )
        assert second_try.allowed is True
        settle_reliable_outbound_attempt(
            reopened,
            delivery_key="reply:retry_1",
            outcome="sent",
        )
        dup_after_sent = prepare_reliable_outbound_plan(
            delivery_key="reply:retry_1",
            text="重新试一次。",
            channel="onebot",
            ledger=reopened,
        )
        assert dup_after_sent.allowed is False
        assert dup_after_sent.reason == "sent"

    def test_web_instant_zero_delay_and_async_im_cadence_with_quote_safe_chunks(self) -> None:
        quoted_speech = "他说：“你好。我在。别怕！”然后挥了挥手。我当时一下子就笑出来了！"

        web_plan = prepare_reliable_outbound_plan(
            delivery_key="reply:web_1",
            text=quoted_speech,
            channel="web",
            mode="realistic",
            social_battery=0.1,
            is_busy=True,
        )
        assert web_plan.allowed is True
        assert web_plan.channel_delay_ms == 0
        assert 2 <= len(web_plan.chunks) <= MAX_CHUNKS
        assert any("“你好。我在。别怕！”" in c.text for c in web_plan.chunks)
        assert "".join(c.text for c in web_plan.chunks) == quoted_speech
        assert sum(c.delay_ms for c in web_plan.chunks) <= MAX_TOTAL_DELAY_MS

        im_gentle_high = prepare_reliable_outbound_plan(
            delivery_key="reply:im_1",
            text=quoted_speech,
            channel="qqbot",
            mode="gentle",
            social_battery=0.95,
        )
        im_gentle_low = prepare_reliable_outbound_plan(
            delivery_key="reply:im_2",
            text=quoted_speech,
            channel="qqbot",
            mode="gentle",
            social_battery=0.15,
        )
        assert GENTLE_DELAY_MIN_MS <= im_gentle_high.channel_delay_ms <= GENTLE_DELAY_MAX_MS
        assert GENTLE_DELAY_MIN_MS <= im_gentle_low.channel_delay_ms <= GENTLE_DELAY_MAX_MS
        assert im_gentle_low.channel_delay_ms > im_gentle_high.channel_delay_ms

        im_realistic_busy = prepare_reliable_outbound_plan(
            delivery_key="reply:im_3",
            text=quoted_speech,
            channel="onebot",
            mode="realistic",
            social_battery=0.3,
            is_busy=True,
        )
        assert im_realistic_busy.channel_delay_ms >= REALISTIC_DELAY_MIN_MS

        im_urgent = prepare_reliable_outbound_plan(
            delivery_key="reply:im_4",
            text=quoted_speech,
            channel="onebot",
            mode="realistic",
            social_battery=0.1,
            is_busy=True,
            user_urgent=True,
        )
        assert im_urgent.channel_delay_ms == 0


# ---------------------------------------------------------------------------
# W-E: proactive/dispatch pre-send auth + optional ledger idempotency guard
# ---------------------------------------------------------------------------


class TestProactiveDispatchPreSendGuard:
    def test_blocks_stale_drift_and_duplicate_proactive_sends(self, tmp_path: Path) -> None:
        ledger = DeliveryLedgerStore(tmp_path / DELIVERY_LEDGER_FILENAME)

        # 窗口漂移 -> 阻断且不占账本
        drifted = guard_proactive_pre_send(
            opportunity_id="opp_1",
            auth_snapshot=PreSendAuthSnapshot(
                expected_window_id="win_old",
                current_window_id="win_new",
            ),
            delivery_ledger=ledger,
        )
        assert drifted.allowed is False
        assert drifted.reason == "window_drift"
        assert drifted.ledger_claimed is False

        # 正常放行并结算为 sent -> 再次发送被幂等账本拦截
        first = guard_proactive_pre_send(
            opportunity_id="opp_1",
            auth_snapshot=PreSendAuthSnapshot(
                expected_window_id="win_new",
                current_window_id="win_new",
            ),
            delivery_ledger=ledger,
        )
        assert first.allowed is True
        assert first.ledger_claimed is True
        settle_proactive_ledger_attempt(ledger, opportunity_id="opp_1", state="sent")

        dup = guard_proactive_pre_send(
            opportunity_id="opp_1",
            auth_snapshot=PreSendAuthSnapshot(
                expected_window_id="win_new",
                current_window_id="win_new",
            ),
            delivery_ledger=ledger,
        )
        assert dup.allowed is False
        assert dup.reason == "sent"

        # uncertain -> unknown_timeout 永不重放
        second = guard_proactive_pre_send(
            opportunity_id="opp_2",
            delivery_ledger=ledger,
        )
        assert second.allowed is True
        settle_proactive_ledger_attempt(
            ledger, opportunity_id="opp_2", state="uncertain", reason="timeout"
        )
        dup_uncertain = guard_proactive_pre_send(
            opportunity_id="opp_2",
            delivery_ledger=ledger,
        )
        assert dup_uncertain.allowed is False
        assert dup_uncertain.reason == "unknown_timeout"

    def test_ledger_error_fails_closed(self) -> None:
        class _BrokenLedger:
            def begin_attempt(self, *_args, **_kwargs):
                raise OSError("disk unavailable")

        blocked = guard_proactive_pre_send(
            opportunity_id="opp_err",
            delivery_ledger=_BrokenLedger(),  # type: ignore[arg-type]
        )
        assert blocked.allowed is False
        assert blocked.reason == "ledger_error:OSError"
        assert blocked.ledger_claimed is False
