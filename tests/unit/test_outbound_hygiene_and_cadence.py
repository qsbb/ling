"""Unit tests for Sprint A2 (outbound_hygiene.py) and Sprint A3 (cadence.py v2)."""

from __future__ import annotations

import copy
import math

import pytest

from ling.kernel.cadence import (
    GENTLE_DELAY_MAX_MS,
    GENTLE_DELAY_MIN_MS,
    MAX_CHUNKS,
    REALISTIC_DELAY_MAX_MS,
    REALISTIC_DELAY_MIN_MS,
    DeliveryChunk,
    _split_natural_sentences,
    compute_channel_response_delay_ms,
    plan_audio_segment_delays,
    plan_delivery_chunks,
)
from ling.kernel.outbound_hygiene import (
    HYGIENE_STEPS,
    FollowupGuard,
    detect_machine_tells,
    guard_undeclared_tool_call,
    repair_orphan_tool_calls,
    run_outbound_hygiene,
    scrub_audio_placeholder,
    scrub_control_pollution,
    strip_im_markdown,
)

# ---------------------------------------------------------------------------
# A2.0: repair_orphan_tool_calls
# ---------------------------------------------------------------------------


def test_repair_orphan_tool_calls_preserves_paired_and_strips_orphans() -> None:
    paired_messages = [
        {"role": "user", "content": "查一下天气"},
        {
            "role": "assistant",
            "content": "",
            "tool_calls": [{"id": "call_1", "type": "function", "function": {"name": "weather"}}],
        },
        {"role": "tool", "tool_call_id": "call_1", "content": "晴 22C"},
        {"role": "assistant", "content": "今天是晴天，22度。"},
    ]
    snapshot = copy.deepcopy(paired_messages)
    repaired, removed = repair_orphan_tool_calls(paired_messages)
    assert removed == 0
    assert repaired == paired_messages
    assert paired_messages == snapshot

    # 单条无正文的孤儿 tool_call -> 整条 assistant 消息被移除
    orphan_only = [
        {"role": "user", "content": "帮我查一下"},
        {
            "role": "assistant",
            "content": "",
            "tool_calls": [{"id": "call_lost", "type": "function", "function": {"name": "search"}}],
        },
        {"role": "user", "content": "还在吗"},
    ]
    snap_orphan = copy.deepcopy(orphan_only)
    repaired_orphan, removed_orphan = repair_orphan_tool_calls(orphan_only)
    assert removed_orphan == 1
    assert len(repaired_orphan) == 2
    assert [m["role"] for m in repaired_orphan] == ["user", "user"]
    assert orphan_only == snap_orphan  # mutation-free


def test_repair_orphan_tool_calls_keeps_content_partial_pair_and_strips_orphan_tool_result() -> None:
    messages = [
        # 孤立的 role="tool"（前面没有对应的 assistant tool_call）
        {"role": "tool", "tool_call_id": "call_stale", "content": "stale result"},
        # assistant 同时有 content 与孤儿 tool_calls -> 保留 content，去掉 tool_calls
        {
            "role": "assistant",
            "content": "我先记下来。",
            "tool_calls": [{"id": "call_missing", "type": "function", "function": {"name": "note"}}],
        },
        # 部分配对：2 个调用里只有 call_ok 有后续结果
        {
            "role": "assistant",
            "content": "",
            "tool_calls": [
                {"id": "call_ok", "type": "function", "function": {"name": "weather"}},
                {"id": "call_bad", "type": "function", "function": {"name": "news"}},
            ],
        },
        {"role": "tool", "tool_call_id": "call_ok", "content": "ok"},
    ]
    snapshot = copy.deepcopy(messages)
    repaired, removed = repair_orphan_tool_calls(messages)

    assert messages == snapshot  # mutation-free
    assert removed == 3  # call_stale + call_missing + call_bad
    assert len(repaired) == 3
    assert repaired[0] == {"role": "assistant", "content": "我先记下来。"}
    assert "tool_calls" not in repaired[0]
    assert [c["id"] for c in repaired[1]["tool_calls"]] == ["call_ok"]
    assert repaired[2] == {"role": "tool", "tool_call_id": "call_ok", "content": "ok"}


# ---------------------------------------------------------------------------
# A2.1 - A2.5: Outbound hygiene steps & pipeline
# ---------------------------------------------------------------------------


def test_control_pollution_scrubber_skips_code_fence() -> None:
    text = (
        "Stop output. 刚才卡了一下。\n"
        "```text\n"
        "Stop output.\n"
        "Output stopped.\n"
        "```\n"
        "Output stopped. 现在好啦。"
    )
    cleaned, hits = scrub_control_pollution(text)
    assert hits == 2
    assert "```text\nStop output.\nOutput stopped.\n```" in cleaned
    assert not cleaned.startswith("Stop output.")
    assert "现在好啦。" in cleaned


def test_audio_placeholder_scrubber_respects_delivery_flag_and_conflict() -> None:
    sample = "<audio already sent> 我刚发了语音给你哦。"
    # 未送达时必须保留（区分力：False vs True）
    kept, kept_hits = scrub_audio_placeholder(sample, audio_delivered=False)
    assert kept_hits == 0
    assert kept == sample

    # 已送达且无矛盾时清除
    cleaned, clean_hits = scrub_audio_placeholder(sample, audio_delivered=True)
    assert clean_hits == 1
    assert "<audio already sent>" not in cleaned
    assert cleaned == "我刚发了语音给你哦。"

    # 已送达但正文声称“发不了语音”存在语义冲突 -> 不静默清除
    conflict = "[语音已发送] 抱歉我现在无法发送语音。"
    conflict_out, conflict_hits = scrub_audio_placeholder(conflict, audio_delivered=True)
    assert conflict_hits == 0
    assert conflict_out == conflict


def test_strip_im_markdown_preserves_fenced_code_and_prose_hashes() -> None:
    sample = (
        "### 今日安排\n"
        "这是 **重点**，记住 issue #3 和 C# 语法，还有 *笑*。\n"
        "```python\n"
        "# 这是代码注释\n"
        "title = '**保留粗体**'\n"
        "```\n"
        "详情看 [文档](https://example.com/doc) 里的 `config.yaml`。"
    )
    stripped, hits = strip_im_markdown(sample)
    assert hits >= 4
    assert "### " not in stripped
    assert "**重点**" not in stripped
    assert "重点" in stripped
    assert "issue #3" in stripped
    assert "C#" in stripped
    assert "*笑*" in stripped
    assert "文档 (https://example.com/doc)" in stripped
    assert "config.yaml" in stripped
    # 围栏代码块内容逐字保留
    assert "```python\n# 这是代码注释\ntitle = '**保留粗体**'\n```" in stripped

    # Web 通道走管线时不剥离 Markdown
    web_report = run_outbound_hygiene(sample, channel="web")
    assert web_report.hits["im_markdown"] == 0
    assert web_report.text == sample

    # IM 通道走管线时剥离 Markdown 且保留代码块
    qq_report = run_outbound_hygiene(sample, channel="qqbot")
    assert qq_report.hits["im_markdown"] >= 4
    assert "```python\n# 这是代码注释\ntitle = '**保留粗体**'\n```" in qq_report.text
    assert "**重点**" not in qq_report.text


def test_followup_guard_streak_subject_isolation_and_no_empty_wipe() -> None:
    guard = FollowupGuard(threshold=2)
    closing_reply = "明天上午十点开会。还有什么可以帮您的吗？"

    # Subject A 第 1 次：记录 streak=1 但不剥离
    out1, hit1 = guard.process("user_a", closing_reply)
    assert hit1 == 0
    assert out1 == closing_reply
    assert guard.streak("user_a") == 1

    # Subject B 独立计数：不受 Subject A 影响
    out_b, hit_b = guard.process("user_b", closing_reply)
    assert hit_b == 0
    assert out_b == closing_reply
    assert guard.streak("user_b") == 1

    # Subject A 第 2 次：达到阈值，剥离尾部套话
    out2, hit2 = guard.process("user_a", closing_reply)
    assert hit2 == 1
    assert out2 == "明天上午十点开会。"
    assert guard.streak("user_a") == 2

    # 正常回复清零 streak
    normal_out, normal_hit = guard.process("user_a", "好呀，晚点见！")
    assert normal_hit == 0
    assert normal_out == "好呀，晚点见！"
    assert guard.streak("user_a") == 0

    # 整条回复只有客服尾句时，不把回复清空
    only_closing_guard = FollowupGuard(threshold=1)
    only_out, only_hit = only_closing_guard.process("user_c", "还有什么可以帮您的吗？")
    assert only_hit == 0
    assert only_out == "还有什么可以帮您的吗？"


def test_guard_undeclared_tool_call() -> None:
    assert guard_undeclared_tool_call("web_search", {"web_search", "read_note"}) is True
    assert guard_undeclared_tool_call("delete_all", {"web_search", "read_note"}) is False
    # allowed_tools 为空集或 None 时一律拒绝（绝不放行）
    assert guard_undeclared_tool_call("web_search", set()) is False
    assert guard_undeclared_tool_call("web_search", None) is False
    assert guard_undeclared_tool_call("", {"web_search"}) is False


def test_run_outbound_hygiene_pipeline_all_steps_and_clean_passthrough() -> None:
    guard = FollowupGuard(threshold=2)
    # 先预热 1 次连击，让下一条触发 followup_closing
    guard.process("u1", "好的。希望这能帮到你！")

    dirty = (
        "Stop output. <audio already sent> "
        "### 小结\n这是 **结果**。如果你还有任何问题请随时告诉我！"
    )
    report = run_outbound_hygiene(
        dirty,
        channel="wechat",
        audio_delivered=True,
        subject_id="u1",
        guard=guard,
        tool_names=["web_search", "secret_exec"],
        allowed_tools={"web_search"},
    )
    assert tuple(report.hits.keys()) == HYGIENE_STEPS
    assert report.hits["control_pollution"] == 1
    assert report.hits["audio_placeholder"] == 1
    assert report.hits["im_markdown"] >= 2
    assert report.hits["followup_closing"] == 1
    assert report.hits["empty_reply"] == 0
    assert report.hits["undeclared_tool"] == 1
    assert report.undeclared_tools == ("secret_exec",)
    assert report.empty_after_clean is False
    assert report.machine_tells == []
    assert "Stop output." not in report.text
    assert "<audio already sent>" not in report.text
    assert "**结果**" not in report.text
    assert "随时告诉我" not in report.text

    # 干净文本 -> hits 全 0，文本不变
    clean = "今天晚风很舒服呀，你下班了吗？"
    clean_report = run_outbound_hygiene(clean, channel="onebot", subject_id="u2", guard=guard)
    assert all(v == 0 for v in clean_report.hits.values())
    assert clean_report.text == clean
    assert clean_report.machine_tells == []
    assert clean_report.empty_after_clean is False

    # 清理后变空（未送达语音）-> empty_reply 看门狗触发
    empty_report = run_outbound_hygiene("Stop output.", channel="qqbot", audio_delivered=False)
    assert empty_report.empty_after_clean is True
    assert empty_report.hits["empty_reply"] == 1
    assert empty_report.machine_tells == ["empty_reply"]

    # audio_delivered=False 时，占位符保留且被检测器标出
    undelivered = run_outbound_hygiene(
        "<audio already sent> 你听听看。", channel="qqbot", audio_delivered=False
    )
    assert undelivered.hits["audio_placeholder"] == 0
    assert "<audio already sent>" in undelivered.text
    assert "leaked_audio_placeholder" in undelivered.machine_tells


def test_detect_machine_tells_covers_every_label() -> None:
    assert detect_machine_tells("   \n\t", channel="web") == ["empty_reply"]
    assert detect_machine_tells("今天吃拉面吧！", channel="qqbot") == []
    assert "customer_service_closing" in detect_machine_tells(
        "已经整理好啦。还有什么可以帮您的吗？", channel="web"
    )
    assert "im_markdown" in detect_machine_tells("这是 **粗体** 文本", channel="qqbot")
    assert "im_markdown" not in detect_machine_tells("这是 **粗体** 文本", channel="web")
    assert "control_pollution" in detect_machine_tells("Output stopped. 刚才断了", channel="web")
    assert "leaked_audio_placeholder" in detect_machine_tells(
        "[语音已发送] 晚安", channel="onebot"
    )


# ---------------------------------------------------------------------------
# A3: Cadence v2 (quote/bracket-safe splitting, WAV pacing, channel delay)
# ---------------------------------------------------------------------------


def test_cadence_quote_and_bracket_safe_splitting() -> None:
    # 中文双引号内部句号不得切分
    quoted = "他说：“你好。我在。”然后走了。"
    quoted_chunks = plan_delivery_chunks(quoted)
    assert len(quoted_chunks) == 1
    assert quoted_chunks[0].text == quoted

    # 引号外照常切分，引号内保持完整
    multi_quoted = "他说：“你好。我在。别怕！”然后挥了挥手。我当时一下子就笑出来了！"
    chunks = plan_delivery_chunks(multi_quoted)
    assert 2 <= len(chunks) <= MAX_CHUNKS
    assert any("“你好。我在。别怕！”" in c.text for c in chunks)
    assert "".join(c.text for c in chunks) == multi_quoted

    # 书名号、中文括号、ASCII 双引号、日式引号均不可在内部切分
    book = "我最近在重温《三体。黑暗森林》，越看越上头！你看过这本吗？"
    book_chunks = plan_delivery_chunks(book)
    assert len(book_chunks) == 2
    assert "《三体。黑暗森林》" in book_chunks[0].text

    parens = "今天外面（风好大。还下小雨。）还是窝在家里吧！晚上煮点热汤喝？"
    paren_chunks = plan_delivery_chunks(parens)
    assert len(paren_chunks) == 2
    assert "（风好大。还下小雨。）" in paren_chunks[0].text

    ascii_and_jp = '他说"Wait. Hold on!"然后递给我一张「早安。加油！」的便利贴。好暖心呀！'
    aj_chunks = plan_delivery_chunks(ascii_and_jp)
    assert len(aj_chunks) == 2
    assert '"Wait. Hold on!"' in aj_chunks[0].text
    assert "「早安。加油！」" in aj_chunks[0].text

    # 未闭合引号：不抛错，不在未闭合引号内部切分
    unclosed = "今天路过一家很香的面包店！老板笑着说：“刚出炉的。趁热吃"
    unclosed_chunks = plan_delivery_chunks(unclosed)
    assert len(unclosed_chunks) == 2
    assert unclosed_chunks[0].text == "今天路过一家很香的面包店！"
    assert unclosed_chunks[1].text == "老板笑着说：“刚出炉的。趁热吃"

    # 直接调用 _split_natural_sentences 对围栏代码块也不在内部切分
    fenced = "先看这段。\n```python\nprint('a。b！')\n```\n再看后面。"
    fenced_segs = _split_natural_sentences(fenced)
    assert any("```python\nprint('a。b！')\n```" in seg for seg in fenced_segs)
    assert plan_delivery_chunks(fenced) == [DeliveryChunk(text=fenced, delay_ms=0)]


def test_plan_audio_segment_delays_monotonic_quantized_and_safe() -> None:
    assert plan_audio_segment_delays([]) == []

    durations = [0.0, -2.0, math.nan, 0.8, 1.5, 3.0, 5.2]
    delays = plan_audio_segment_delays(durations, ms_per_sec=850.0, poll_interval_ms=50)
    assert len(delays) == len(durations)
    assert delays[0] == 0
    assert delays[1] == 0
    assert delays[2] == 0
    assert all(d >= 0 for d in delays)
    assert all(d % 50 == 0 for d in delays)
    # 正时长单调递增 -> 延迟单调不减且整体增长
    pos_delays = delays[3:]
    assert pos_delays == sorted(pos_delays)
    assert pos_delays[-1] > pos_delays[0] > 0


def test_compute_channel_response_delay_ms_tiers_and_determinism() -> None:
    # 三条独立返回 0 的路径：web / instant / user_urgent
    assert (
        compute_channel_response_delay_ms(
            channel="web", mode="realistic", social_battery=0.1, is_busy=True
        )
        == 0
    )
    assert (
        compute_channel_response_delay_ms(
            channel="qqbot", mode="instant", social_battery=0.1, is_busy=True
        )
        == 0
    )
    assert (
        compute_channel_response_delay_ms(
            channel="wechat",
            mode="realistic",
            social_battery=0.1,
            is_busy=True,
            user_urgent=True,
        )
        == 0
    )

    # gentle 档：严格落在 [10_000, 180_000]
    g_fresh = compute_channel_response_delay_ms(
        channel="qqbot", mode="gentle", social_battery=0.95, is_busy=False
    )
    g_tired = compute_channel_response_delay_ms(
        channel="qqbot", mode="gentle", social_battery=0.2, is_busy=False
    )
    g_busy = compute_channel_response_delay_ms(
        channel="qqbot", mode="gentle", social_battery=0.2, is_busy=True
    )
    for val in (g_fresh, g_tired, g_busy):
        assert GENTLE_DELAY_MIN_MS <= val <= GENTLE_DELAY_MAX_MS
    assert g_fresh < g_tired < g_busy

    # realistic 档：忙或低电量 -> [300_000, 1_200_000]
    r_busy = compute_channel_response_delay_ms(
        channel="onebot", mode="realistic", social_battery=0.8, is_busy=True
    )
    r_low_bat = compute_channel_response_delay_ms(
        channel="onebot", mode="realistic", social_battery=0.3, is_busy=False
    )
    r_both = compute_channel_response_delay_ms(
        channel="onebot", mode="realistic", social_battery=0.05, is_busy=True
    )
    for val in (r_busy, r_low_bat, r_both):
        assert REALISTIC_DELAY_MIN_MS <= val <= REALISTIC_DELAY_MAX_MS
    assert r_both >= r_busy

    # realistic 档：不忙且高电量 -> 明显低于 300_000（区分力）
    r_idle = compute_channel_response_delay_ms(
        channel="onebot", mode="realistic", social_battery=0.9, is_busy=False
    )
    assert GENTLE_DELAY_MIN_MS <= r_idle < REALISTIC_DELAY_MIN_MS

    # 确定性：同输入同输出
    assert (
        compute_channel_response_delay_ms(
            channel="qqbot", mode="realistic", social_battery=0.35, is_busy=True
        )
        == compute_channel_response_delay_ms(
            channel="qqbot", mode="realistic", social_battery=0.35, is_busy=True
        )
    )

    with pytest.raises(ValueError):
        compute_channel_response_delay_ms(channel="qqbot", mode="unknown")  # type: ignore[arg-type]


def test_plain_im_keeps_operators_and_visible_corrections():
    for text in (">0.75 才及格", "> 38.5°C", ">_< 你怎么又逗我", "2**3**2", "你选~~左边~~右边。"):
        assert strip_im_markdown(text) == (text, 0)
    original = "> 真正的引用\n这是**重点**，算式为 \x602**3**2\x60。"
    assert strip_im_markdown(original) == ("真正的引用\n这是重点，算式为 2**3**2。", 3)
