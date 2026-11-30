"""入站聚合器与零 LLM 社交微守卫（Sprint A1）单测。"""

from __future__ import annotations

import pytest

from ling.kernel import autonomy
from ling.kernel.inbound_aggregator import (
    SILENCE_MARKER,
    AirGuard,
    InboundAggregator,
    InboundTurnItem,
    classify_group_target,
    classify_steering,
    is_explicit_silence,
    merge_inbound_items,
    resolve_reverse_wake,
    strip_silence_marker,
)


def _item(text="", *, ts=0, sender="u1", mid="", images=(), bare=False):
    return InboundTurnItem(
        text=text,
        image_urls=images,
        timestamp_ms=ts,
        sender_id=sender,
        message_id=mid,
        is_bare_at=bare,
    )


# ---------------------------------------------------------------- merge


class TestMerge:
    def test_append_joins_text_in_time_order_and_keeps_all_images(self):
        merged = merge_inbound_items(
            [
                _item("第二句", ts=200, images=["b.png"]),
                _item("第一句", ts=100, images=["a.png"]),
                _item("第三句", ts=300),
            ]
        )
        assert merged.text == "第一句\n第二句\n第三句"
        assert merged.image_urls == ("a.png", "b.png")
        assert merged.count == 3
        assert (merged.first_timestamp_ms, merged.last_timestamp_ms) == (100, 300)

    def test_replace_keeps_last_text_but_images_of_superseded_turns_survive(self):
        merged = merge_inbound_items(
            [
                _item("旧的", ts=1, images=["old.png"]),
                _item("新的", ts=2, images=["new.png"]),
            ],
            mode="replace",
        )
        assert merged.text == "新的"
        assert merged.image_urls == ("old.png", "new.png")

    def test_replace_skips_trailing_empty_text(self):
        merged = merge_inbound_items(
            [_item("看这个", ts=1), _item("", ts=2, images=["x.png"])], mode="replace"
        )
        assert merged.text == "看这个"
        assert merged.image_urls == ("x.png",)

    def test_duplicate_images_deduped_keeping_first_position(self):
        merged = merge_inbound_items(
            [_item("a", ts=1, images=["1", "2"]), _item("b", ts=2, images=["2", "3"])]
        )
        assert merged.image_urls == ("1", "2", "3")

    def test_image_only_items_give_empty_text(self):
        merged = merge_inbound_items([_item("", ts=1, images=["a"]), _item("  ", ts=2)])
        assert merged.text == ""
        assert merged.image_urls == ("a",)

    def test_same_timestamp_is_stable(self):
        merged = merge_inbound_items([_item("甲", ts=5), _item("乙", ts=5)])
        assert merged.text == "甲\n乙"

    def test_deterministic(self):
        items = [_item("x", ts=2, images=["i"]), _item("y", ts=1)]
        assert merge_inbound_items(items) == merge_inbound_items(list(items))

    def test_sender_and_message_ids(self):
        merged = merge_inbound_items(
            [_item("a", ts=1, sender="u1", mid="m1"), _item("b", ts=2, sender="u2", mid="m2")]
        )
        assert merged.sender_id == "u2"
        assert merged.sender_ids == ("u1", "u2")
        assert merged.message_ids == ("m1", "m2")

    def test_single_item(self):
        merged = merge_inbound_items([_item("only", ts=9, images=["z"])])
        assert (merged.text, merged.image_urls, merged.count) == ("only", ("z",), 1)

    def test_empty_raises(self):
        with pytest.raises(ValueError):
            merge_inbound_items([])

    def test_unknown_mode_raises(self):
        with pytest.raises(ValueError):
            merge_inbound_items([_item("a")], mode="bogus")  # type: ignore[arg-type]

    def test_item_image_urls_coerced_to_tuple_and_input_not_mutated(self):
        src = ["a"]
        it = _item("t", images=src)
        assert it.image_urls == ("a",)
        src.append("b")
        assert it.image_urls == ("a",)


# ---------------------------------------------------------------- aggregator


class TestAggregator:
    def test_default_debounce_per_channel(self):
        agg = InboundAggregator()
        assert agg.debounce_ms_for("web") == 0
        for ch in ("onebot", "qqbot", "wechat"):
            assert agg.debounce_ms_for(ch) == 1000

    def test_override_and_unknown_channel_default(self):
        agg = InboundAggregator({"web": 400, "wechat": 1500}, default_debounce_ms=7)
        assert agg.debounce_ms_for("web") == 400
        assert agg.debounce_ms_for("wechat") == 1500
        assert agg.debounce_ms_for("onebot") == 1000
        assert agg.debounce_ms_for("telegram") == 7

    def test_negative_debounce_rejected(self):
        with pytest.raises(ValueError):
            InboundAggregator({"web": -1})
        with pytest.raises(ValueError):
            InboundAggregator(default_debounce_ms=-1)

    def test_web_ready_immediately(self):
        agg = InboundAggregator()
        agg.push("k", "web", _item("hi", ts=1000))
        assert agg.ready_at_ms("k") == 1000
        assert agg.is_ready("k", 1000)

    def test_im_waits_for_quiet_window_and_extends_on_new_bubble(self):
        agg = InboundAggregator()
        agg.push("k", "qqbot", _item("a", ts=1000))
        assert not agg.is_ready("k", 1999)
        assert agg.is_ready("k", 2000)  # 边界：恰好满 1000ms
        agg.push("k", "qqbot", _item("b", ts=1800, images=["p.png"]))
        assert not agg.is_ready("k", 2000)  # 新气泡把窗口顺延
        assert agg.is_ready("k", 2800)
        merged = agg.take("k")
        assert merged is not None
        assert merged.text == "a\nb"
        assert merged.image_urls == ("p.png",)

    def test_take_clears_and_keys_isolated(self):
        agg = InboundAggregator()
        agg.push("k1", "web", _item("a", ts=1))
        agg.push("k2", "web", _item("b", ts=1))
        assert agg.take("k1") is not None
        assert agg.take("k1") is None
        assert agg.pending("k1") == ()
        assert [i.text for i in agg.pending("k2")] == ["b"]
        assert agg.ready_at_ms("k1") is None
        assert not agg.is_ready("k1", 10**9)

    def test_push_reports_steering_against_buffer(self):
        agg = InboundAggregator()
        assert agg.push("k", "web", _item("帮我订明天去上海的机票", ts=1)) is None
        assert agg.push("k", "web", _item("等等", ts=2)) == "preempt_only"
        assert agg.push("k", "web", _item("还有要靠窗", ts=3)) == "same_task"


# ---------------------------------------------------------------- steering


class TestSteering:
    @pytest.mark.parametrize("new", ["等等", "等一下！", "停", "算了", "stop", "Hold on", "先别说"])
    def test_preempt_only(self, new):
        assert classify_steering("帮我写个周报", new) == "preempt_only"

    @pytest.mark.parametrize(
        "new", ["还有要加上本周数据", "不是，我是说月报", "对了顺便加个目录", "Actually make it monthly"]
    )
    def test_same_task_by_marker(self, new):
        assert classify_steering("帮我写个周报", new) == "same_task"

    def test_same_task_by_overlap(self):
        assert classify_steering("帮我写个周报", "帮我写个周报吧") == "same_task"

    def test_new_task(self):
        assert classify_steering("帮我写个周报", "今天晚上吃什么好呢") == "new_task"

    def test_empty_new_text_is_same_task(self):
        assert classify_steering("帮我写个周报", "") == "same_task"

    def test_empty_prev_with_real_new_text_is_new_task(self):
        assert classify_steering("", "你好呀") == "new_task"

    def test_preempt_word_inside_a_sentence_is_not_preempt(self):
        # 区分力："停车场在哪" 含「停」，但不是打断。
        assert classify_steering("帮我写个周报", "停车场在哪里") != "preempt_only"


# ---------------------------------------------------------------- reverse wake


class TestReverseWake:
    def test_recovers_text_and_images_within_gap(self):
        prev = _item("这张图是什么", ts=1000, images=["pic.png"], mid="m1")
        cur = _item("@Bot", ts=5000, mid="m2", bare=True)
        out = resolve_reverse_wake([prev], cur)
        assert out.text == "这张图是什么"
        assert out.image_urls == ("pic.png",)
        assert out.message_id == "m2"
        assert out.timestamp_ms == 5000
        assert out.is_bare_at is False

    def test_boundary_exactly_max_gap_ok_one_ms_over_not(self):
        prev = _item("正文", ts=0)
        assert resolve_reverse_wake([prev], _item("@", ts=30_000, bare=True)).text == "正文"
        cur = _item("@", ts=30_001, bare=True)
        assert resolve_reverse_wake([prev], cur) is cur

    def test_custom_max_gap(self):
        prev = _item("正文", ts=0)
        cur = _item("@", ts=2_001, bare=True)
        assert resolve_reverse_wake([prev], cur, max_gap_ms=2_000) is cur

    def test_different_sender_not_recovered(self):
        prev = _item("别人说的", ts=1000, sender="u2")
        cur = _item("@", ts=2000, sender="u1", bare=True)
        assert resolve_reverse_wake([prev], cur) is cur

    def test_non_bare_current_returned_unchanged(self):
        prev = _item("上一句", ts=1000)
        cur = _item("@Bot 你好", ts=2000)  # is_bare_at False
        assert resolve_reverse_wake([prev], cur) is cur

    def test_picks_latest_same_sender_not_other_senders_interjection(self):
        recent = [
            _item("较早", ts=1000),
            _item("插话", ts=2000, sender="u2"),
            _item("最近", ts=3000),
        ]
        out = resolve_reverse_wake(recent, _item("@", ts=4000, bare=True))
        assert out.text == "最近"

    def test_ignores_earlier_bare_at_and_future_and_empty_items(self):
        recent = [
            _item("@", ts=1000, bare=True),
            _item("", ts=1500),
            _item("来自未来", ts=9000),
        ]
        cur = _item("@", ts=2000, bare=True)
        assert resolve_reverse_wake(recent, cur) is cur

    def test_image_only_previous_message_is_recovered(self):
        prev = _item("", ts=1000, images=["only.png"])
        out = resolve_reverse_wake([prev], _item("@", ts=2000, bare=True))
        assert out.image_urls == ("only.png",)
        assert out.text == ""

    def test_does_not_recover_itself(self):
        cur = _item("@", ts=2000, mid="m", bare=True)
        same_id = _item("自己", ts=1999, mid="m")
        assert resolve_reverse_wake([same_id], cur) is cur

    def test_no_history(self):
        cur = _item("@", ts=1, bare=True)
        assert resolve_reverse_wake([], cur) is cur


# ---------------------------------------------------------------- AirGuard


def _say(g, text, who, *, bot, ts, win="w"):
    return g.observe(win, text, speaker_id=who, is_bot=bot, timestamp_ms=ts)


class TestAirGuard:
    def test_single_goodnight_is_allowed(self):
        g = AirGuard()
        assert _say(g, "晚安", "u", bot=False, ts=0).allow

    def test_closure_pingpong_blocks_third_closer(self):
        g = AirGuard()
        assert _say(g, "晚安", "u", bot=False, ts=0).allow
        assert _say(g, "你也早点睡", "bot", bot=True, ts=1000).allow  # 第二轮仍放行
        d = _say(g, "好", "u", bot=False, ts=2000)
        assert not d.allow
        assert d.reason == "polite_closure_loop"

    def test_reason_for_each_closure_vocab(self):
        for a, b, c in [("拜拜", "再见", "先忙了"), ("早点睡", "好梦", "晚安")]:
            g = AirGuard()
            _say(g, a, "u", bot=False, ts=0)
            _say(g, b, "bot", bot=True, ts=1)
            assert not _say(g, c, "u", bot=False, ts=2).allow

    def test_real_message_resets_the_run(self):
        g = AirGuard()
        _say(g, "晚安", "u", bot=False, ts=0)
        _say(g, "晚安", "bot", bot=True, ts=1)
        _say(g, "对了明天的会议几点开始", "u", bot=False, ts=2)
        assert _say(g, "晚安", "u", bot=False, ts=3).allow

    def test_acks_alone_are_not_a_closure_loop(self):
        # 区分力：没有任何告别，纯「好/嗯」不熔断。
        g = AirGuard()
        for i, w in enumerate(["好", "嗯", "好的", "嗯嗯"]):
            assert _say(g, w, "u" if i % 2 == 0 else "bot", bot=i % 2 == 1, ts=i).allow

    def test_long_message_with_farewell_word_is_not_closure(self):
        g = AirGuard()
        _say(g, "晚安", "u", bot=False, ts=0)
        _say(g, "晚安", "bot", bot=True, ts=1)
        assert _say(g, "晚安之前我想再确认一下明天的行程安排可以吗", "u", bot=False, ts=2).allow

    def test_question_with_farewell_word_is_not_closure(self):
        g = AirGuard()
        _say(g, "晚安", "u", bot=False, ts=0)
        _say(g, "晚安", "bot", bot=True, ts=1)
        assert _say(g, "你先睡吗？", "u", bot=False, ts=2).allow

    def test_same_speaker_alone_cannot_trigger_loop(self):
        g = AirGuard()
        for i in range(4):
            d = _say(g, "晚安", "u", bot=False, ts=i)
        assert d.allow  # 只有一个说话人 → 不是「互相」客套

    def test_windows_are_isolated(self):
        g = AirGuard()
        _say(g, "晚安", "u", bot=False, ts=0, win="a")
        _say(g, "晚安", "bot", bot=True, ts=1, win="a")
        assert _say(g, "好", "u", bot=False, ts=2, win="b").allow
        assert not _say(g, "好", "u", bot=False, ts=2, win="a").allow

    def test_old_events_slide_out_of_window(self):
        g = AirGuard(window_ms=10_000)
        _say(g, "晚安", "u", bot=False, ts=0)
        _say(g, "晚安", "bot", bot=True, ts=1)
        assert _say(g, "好", "u", bot=False, ts=20_000).allow

    def test_reset(self):
        g = AirGuard()
        _say(g, "晚安", "u", bot=False, ts=0)
        _say(g, "晚安", "bot", bot=True, ts=1)
        g.reset("w")
        assert _say(g, "好", "u", bot=False, ts=2).allow

    def test_multi_bot_pingpong_blocked_at_limit(self):
        g = AirGuard(bot_run_limit=4)
        ts = 0
        decisions = []
        for i in range(6):
            who = "botA" if i % 2 == 0 else "botB"
            decisions.append(_say(g, f"我觉得第{i}个观点很有意思", who, bot=True, ts=ts))
            ts += 2000
        assert [d.allow for d in decisions] == [True, True, True, True, False, False]
        assert decisions[4].reason == "bot_ping_pong"

    def test_human_message_breaks_bot_run(self):
        g = AirGuard(bot_run_limit=4)
        for i in range(3):
            _say(g, f"观点{i}", "botA" if i % 2 == 0 else "botB", bot=True, ts=i * 1000)
        _say(g, "你们在聊什么", "human", bot=False, ts=3500)
        for i in range(3):
            d = _say(g, f"继续{i}", "botA" if i % 2 == 0 else "botB", bot=True, ts=4000 + i * 1000)
            assert d.allow

    def test_slow_bot_exchange_not_blocked(self):
        g = AirGuard(bot_run_limit=4, bot_gap_ms=15_000)
        for i in range(8):
            d = _say(g, f"消息{i}", "botA" if i % 2 == 0 else "botB", bot=True, ts=i * 60_000)
            assert d.allow

    def test_single_bot_monologue_not_blocked(self):
        g = AirGuard(bot_run_limit=4)
        for i in range(8):
            assert _say(g, f"独白{i}", "botA", bot=True, ts=i * 1000).allow


# ---------------------------------------------------------------- 7-tier classifier


def _t(**kw):
    base = dict(
        is_at_bot=False,
        is_reply_to_bot=False,
        is_reply_to_other=False,
        mentions_bot_name=False,
        mentions_other_name=False,
        is_group_broadcast=False,
        recent_bot_speaker_match=False,
    )
    base.update(kw)
    return classify_group_target(**base)


class TestGroupTarget:
    def test_tier1_at_bot(self):
        assert _t(is_at_bot=True) == "to_bot"

    def test_tier1_beats_everything_else(self):
        assert (
            _t(
                is_at_bot=True,
                is_reply_to_other=True,
                mentions_other_name=True,
                is_group_broadcast=True,
            )
            == "to_bot"
        )

    def test_tier2_reply_to_bot(self):
        assert _t(is_reply_to_bot=True, mentions_other_name=True) == "to_bot"

    def test_tier3_reply_to_other(self):
        assert _t(is_reply_to_other=True) == "to_other"

    def test_tier3_reply_to_other_but_names_bot_is_ambiguous(self):
        assert _t(is_reply_to_other=True, mentions_bot_name=True) == "ambiguous"

    def test_tier4_mentions_bot_name(self):
        assert _t(mentions_bot_name=True) == "to_bot"

    def test_tier4_names_both_is_ambiguous(self):
        assert _t(mentions_bot_name=True, mentions_other_name=True) == "ambiguous"

    def test_tier5_mentions_other_name(self):
        assert _t(mentions_other_name=True) == "to_other"

    def test_tier5_beats_broadcast(self):
        assert _t(mentions_other_name=True, is_group_broadcast=True) == "to_other"

    def test_tier6_broadcast(self):
        assert _t(is_group_broadcast=True) == "to_group"

    def test_tier6_beats_recent_speaker(self):
        assert _t(is_group_broadcast=True, recent_bot_speaker_match=True) == "to_group"

    def test_tier7_recent_bot_speaker(self):
        assert _t(recent_bot_speaker_match=True) == "to_bot"

    def test_nothing_is_ambiguous(self):
        assert _t() == "ambiguous"

    def test_requires_keyword_arguments(self):
        with pytest.raises(TypeError):
            classify_group_target(True, False, False, False, False, False, False)  # type: ignore[misc]


# ---------------------------------------------------------------- silence marker


class TestSilence:
    def test_marker_value(self):
        assert SILENCE_MARKER == "<SILENCE/>"

    @pytest.mark.parametrize("t", ["<SILENCE/>", "  <SILENCE/>\n", "<silence />", "<SILENCE/><SILENCE/>"])
    def test_explicit_silence_true(self, t):
        assert is_explicit_silence(t)

    @pytest.mark.parametrize("t", ["", "   ", "好的", "好的<SILENCE/>", "SILENCE", "<SILENCE>"])
    def test_explicit_silence_false(self, t):
        assert not is_explicit_silence(t)

    def test_strip_removes_marker_and_trims(self):
        assert strip_silence_marker("好的<SILENCE/>") == "好的"
        assert strip_silence_marker("  <SILENCE/>  ") == ""
        assert strip_silence_marker("a<SILENCE/>b<silence/>c") == "abc"
        assert strip_silence_marker("普通文本") == "普通文本"
        assert strip_silence_marker("") == ""

    def test_strip_and_detect_consistent(self):
        for t in ["<SILENCE/>", "x<SILENCE/>", "x", ""]:
            assert is_explicit_silence(t) == (SILENCE_MARKER in t and strip_silence_marker(t) == "")


# ---------------------------------------------------------------- autonomy wiring


class TestAutonomyWiring:
    def test_reexports_are_the_same_objects(self):
        assert autonomy.SILENCE_MARKER == SILENCE_MARKER
        assert autonomy.classify_group_target is classify_group_target
        assert autonomy.AirGuard is AirGuard
        assert autonomy.is_explicit_silence is is_explicit_silence
        assert autonomy.strip_silence_marker is strip_silence_marker

    def test_existing_public_names_still_exported(self):
        for name in (
            "GROUP_PROFILE",
            "PRIVATE_PROFILE",
            "Followup",
            "AutonomyTurnService",
            "ModelStatus",
            "TurnChoice",
            "make_persona_reader",
            "scenario_key_for",
        ):
            assert name in autonomy.__all__
            assert hasattr(autonomy, name)
