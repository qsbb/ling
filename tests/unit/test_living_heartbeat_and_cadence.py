"""Wave 2（W1–W3）单测：对话后自主代谢、后台心跳联动与自然表达节律（PH-C4 & PH-C5）。"""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from pathlib import Path
from types import SimpleNamespace
from zoneinfo import ZoneInfo

import pytest

from ling.domains.agenda.service import (
    apply_optional_agenda_action,
    build_enriched_agenda_prompt,
)
from ling.domains.media.stickers import StickerStore
from ling.domains.persona.living_state import LIVING_STATE_FILENAME, LivingStateStore
from ling.domains.proactive.service import record_hesitated_unsent_draft
from ling.domains.proactive.unsent_drafts import UNSENT_DRAFTS_FILENAME, UnsentDraftStore
from ling.domains.relationship.strata import STRATA_FILENAME, SharedSymbol, StrataStore
from ling.domains.world.diary import DIARY_FILENAME, DIARY_ORIGIN, DiaryStore
from ling.domains.world.open_loops import OPEN_LOOPS_FILENAME, OpenLoop, OpenLoopStore
from ling.domains.world.reality import WeatherSnapshot
from ling.kernel.cadence import (
    MAX_CHUNKS,
    MAX_TOTAL_DELAY_MS,
    DeliveryChunk,
    plan_delivery_chunks,
)
from ling.kernel.living_hooks import (
    LivingEffect,
    PostTurnMetabolismResult,
    run_post_turn_metabolism,
)
from ling.kernel.outbox import STICKERS_FILENAME, attach_channel_sticker

# ---------------------------------------------------------------------------
# PH-C4: 对话后自主代谢（情绪/电量、线头提取与闭合、暗梗、purge 保护、fail-safe）
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_post_turn_metabolism_updates_state_and_opens_then_resolves_loop(tmp_path: Path) -> None:
    now = datetime(2026, 11, 29, 14, 0, tzinfo=UTC)

    # 第 1 轮：私聊表达开心 + 明天上午十点面试
    res1 = await run_post_turn_metabolism(
        session=None,
        data_dir=tmp_path,
        actor_id="actor_ling",
        subject_id="sub_1",
        user_text="太好了谢谢你！我明天上午十点面试，有点紧张。",
        reply_text="加油呀，明早记得早点出门！",
        is_group=False,
        purge_open=False,
        now=now,
        local_hour=14,
        recent_turns_1h=2,
    )
    assert isinstance(res1, PostTurnMetabolismResult)
    assert res1.state_updated is True
    assert res1.loops_opened == 1
    assert res1.loops_resolved == 0
    assert res1.errors == []

    state = LivingStateStore(tmp_path / LIVING_STATE_FILENAME).get("actor_ling")
    assert state is not None
    assert state.valence == pytest.approx(0.2)
    assert 0.0 <= state.social_battery <= 1.0

    loops = OpenLoopStore(tmp_path / OPEN_LOOPS_FILENAME).list_loops(now=now)
    assert len(loops) == 1
    assert loops[0].owner == "user"
    assert loops[0].subject_id == "sub_1"
    assert loops[0].visibility == "subject_private"
    assert "面试" in loops[0].title

    # 同标题重复触发应防重，不重复开新线头
    res_dup = await run_post_turn_metabolism(
        session=None,
        data_dir=tmp_path,
        actor_id="actor_ling",
        subject_id="sub_1",
        user_text="我明天上午十点面试",
        reply_text="别紧张，稳稳的。",
        is_group=False,
        purge_open=False,
        now=now + timedelta(minutes=10),
        local_hour=14,
    )
    assert res_dup.loops_opened == 0
    assert len(OpenLoopStore(tmp_path / OPEN_LOOPS_FILENAME).list_loops(now=now)) == 1

    # 面试发生在次日上午，次日晚再告知结果。
    later = now + timedelta(days=1, hours=9)
    res2 = await run_post_turn_metabolism(
        session=None,
        data_dir=tmp_path,
        actor_id="actor_ling",
        subject_id="sub_1",
        user_text="面试过了，不过今天累死我了，好烦。",
        reply_text="辛苦啦，赶紧休息吧。",
        is_group=False,
        purge_open=False,
        now=later,
        local_hour=23,
        recent_turns_1h=6,
    )
    assert res2.state_updated is True
    assert res2.loops_resolved == 1
    assert res2.loops_opened == 0

    state_night = LivingStateStore(tmp_path / LIVING_STATE_FILENAME).get("actor_ling")
    assert state_night is not None
    assert state_night.social_battery < state.social_battery
    assert state_night.valence == pytest.approx(state.valence)

    loops_after = OpenLoopStore(tmp_path / OPEN_LOOPS_FILENAME).list_loops(now=later)
    assert len(loops_after) == 1
    assert loops_after[0].state == "resolved"
    assert "面试过了" in loops_after[0].outcome_note


@pytest.mark.asyncio
async def test_relative_plan_uses_message_time_in_local_zone_even_after_midnight(tmp_path: Path) -> None:
    sent = datetime(2026, 11, 30, 23, 55, tzinfo=ZoneInfo("Asia/Shanghai"))
    processed = sent + timedelta(minutes=10)
    result = await run_post_turn_metabolism(
        session=None, data_dir=tmp_path, actor_id="ling", subject_id="speaker",
        user_text="我明天上午十点面试", reply_text="", is_group=False, purge_open=False, now=processed,
        effect=LivingEffect("incoming", frozenset(), "msg", incoming=True, spoken_at=sent.astimezone(UTC)),
    )
    assert result.errors == [] and result.loops_opened == 1
    [loop] = OpenLoopStore(tmp_path / OPEN_LOOPS_FILENAME).list_loops(now=processed)
    assert loop.expected_at == datetime(2026, 12, 1, 2, tzinfo=UTC)


@pytest.mark.asyncio
async def test_post_turn_metabolism_respects_group_visibility_and_symbols(tmp_path: Path) -> None:
    now = datetime(2026, 11, 29, 15, 0, tzinfo=UTC)
    strata = StrataStore(tmp_path / STRATA_FILENAME)
    strata.upsert_symbol(
        SharedSymbol(
            symbol_id="sym_priv",
            subject_id="sub_1",
            visibility="subject_private",
            phrase="夜宵暗号",
            meaning="半夜点烧烤的约定",
            hit_count=1,
            last_used_at=None,
            source_event_ids=[],
        )
    )
    strata.upsert_symbol(
        SharedSymbol(
            symbol_id="sym_grp",
            subject_id="sub_1",
            visibility="group_scope",
            phrase="群里摸鱼",
            meaning="大家一起摸鱼的梗",
            hit_count=2,
            last_used_at=None,
            source_event_ids=[],
        )
    )

    # 群聊中同时出现两个短语：只允许累加 group_scope，绝不碰 subject_private
    res = await run_post_turn_metabolism(
        session=None,
        data_dir=tmp_path,
        actor_id="actor_ling",
        subject_id="sub_1",
        user_text="下周要答辩了，先来群里摸鱼顺便提一下夜宵暗号。",
        reply_text="哈哈群里摸鱼可还行。",
        is_group=True,
        purge_open=False,
        now=now,
    )
    assert res.symbols_bumped == 1
    assert res.loops_opened == 1

    symbols = {s.symbol_id: s for s in strata.list_symbols("sub_1")}
    assert symbols["sym_priv"].hit_count == 1
    assert symbols["sym_grp"].hit_count == 3

    loops = OpenLoopStore(tmp_path / OPEN_LOOPS_FILENAME).list_loops(now=now)
    assert len(loops) == 1
    assert loops[0].visibility == "group_scope"


@pytest.mark.asyncio
async def test_post_turn_metabolism_purge_open_blocks_all_subject_writes(tmp_path: Path) -> None:
    now = datetime(2026, 11, 29, 16, 0, tzinfo=UTC)
    strata = StrataStore(tmp_path / STRATA_FILENAME)
    strata.upsert_symbol(
        SharedSymbol(
            symbol_id="sym_1",
            subject_id="sub_purge",
            visibility="subject_private",
            phrase="老地方",
            meaning="咖啡馆",
            hit_count=1,
            last_used_at=None,
            source_event_ids=[],
        )
    )

    class _FailSession:
        def begin_nested(self):
            raise AssertionError("purge_open=True 时不应触碰数据库自愈")

    res = await run_post_turn_metabolism(
        session=_FailSession(),  # type: ignore[arg-type]
        data_dir=tmp_path,
        actor_id="actor_ling",
        subject_id="sub_purge",
        user_text="我明天上午十点面试，去老地方复习。",
        reply_text="祝顺利。",
        is_group=False,
        purge_open=True,
        now=now,
    )
    assert res.auto_healed == 0
    assert res.loops_opened == 0
    assert res.loops_resolved == 0
    assert res.symbols_bumped == 0
    assert res.errors == []
    assert OpenLoopStore(tmp_path / OPEN_LOOPS_FILENAME).list_loops(now=now) == []
    assert strata.list_symbols("sub_purge")[0].hit_count == 1


@pytest.mark.asyncio
async def test_post_turn_metabolism_storage_failure_is_fail_safe(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    def _boom_save(self, state):  # noqa: ANN001, ANN202
        raise OSError("disk full")

    monkeypatch.setattr(LivingStateStore, "save", _boom_save)

    res = await run_post_turn_metabolism(
        session=None,
        data_dir=tmp_path,
        actor_id="actor_ling",
        subject_id="sub_err",
        user_text="明天要去体检，有点慌。",
        reply_text="早点睡，明天空腹别忘啦。",
        is_group=False,
        purge_open=False,
        now=datetime(2026, 11, 29, 17, 0, tzinfo=UTC),
    )
    # 情绪存储抛错被隔离，不影响线头提取，且函数绝不抛出异常
    assert res.state_updated is False
    assert any("living_state:OSError" in err for err in res.errors)
    assert res.loops_opened == 1


# ---------------------------------------------------------------------------
# W2: 后台心跳（日程+天气+弧线+日记 / 主动消息草稿 / 平台表情包矩阵）
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_enriched_agenda_prompt_and_optional_diary_action(tmp_path: Path) -> None:
    now = datetime(2026, 11, 29, 9, 0, tzinfo=UTC)
    OpenLoopStore(tmp_path / OPEN_LOOPS_FILENAME).add_loop(
        OpenLoop(
            loop_id="arc_piano",
            owner="actor",
            subject_id=None,
            visibility="actor_private",
            title="练习新曲子",
            context_note="刚练完第一段",
            progress_steps=["右手旋律已经顺了"],
            expected_at=None,
            expires_at=now + timedelta(days=5),
            created_at=now,
            updated_at=now,
        )
    )

    class _FakeRealityService:
        async def get_weather(self) -> WeatherSnapshot:
            return WeatherSnapshot(
                city="杭州",
                condition="小雨",
                temperature_c=14.5,
                is_day=True,
                observed_at=now.isoformat(),
                status="ready",
            )

    prompt = await build_enriched_agenda_prompt(
        data_dir=tmp_path,
        persona_summary="温柔爱画画的少女",
        local_date="2026-11-29",
        mood_note="平静",
        now=now,
        reality_service=_FakeRealityService(),
    )
    assert "练习新曲子" in prompt
    assert "右手旋律已经顺了" in prompt
    assert "杭州" in prompt
    assert "小雨" in prompt

    # 天气异常时降级为空，不阻断日程提示词生成
    class _BrokenRealityService:
        async def get_weather(self) -> WeatherSnapshot:
            raise RuntimeError("network down")

    fallback_prompt = await build_enriched_agenda_prompt(
        data_dir=tmp_path,
        persona_summary="温柔爱画画的少女",
        local_date="2026-11-29",
        now=now,
        reality_service=_BrokenRealityService(),
    )
    assert "练习新曲子" in fallback_prompt

    # optional_action.kind == "write_diary" 自动写入 DiaryStore
    entry = apply_optional_agenda_action(
        data_dir=tmp_path,
        optional_action=SimpleNamespace(
            kind="write_diary",
            title="雨天练琴",
            content="窗外下着小雨，把新曲子第一段又顺了一遍。",
        ),
        local_date="2026-11-29",
        mood="calm",
        weather_note="杭州小雨",
    )
    assert entry is not None
    assert entry.origin == DIARY_ORIGIN
    assert entry.fact_eligible is False

    # 也兼容 dict 形式的 "diary_write"
    entry2 = apply_optional_agenda_action(
        data_dir=tmp_path,
        optional_action={"optional_action": "diary_write", "action_hint": "晚饭后散了会儿步。"},
        local_date="2026-11-29",
    )
    assert entry2 is not None

    # "none" 不写入
    assert (
        apply_optional_agenda_action(
            data_dir=tmp_path,
            optional_action={"kind": "none", "content": "ignored"},
        )
        is None
    )

    entries = DiaryStore(tmp_path / DIARY_FILENAME).list_entries()
    assert len(entries) == 2


def test_record_hesitated_unsent_draft_guards_group_and_purge(tmp_path: Path) -> None:
    now = datetime(2026, 11, 29, 23, 30, tzinfo=UTC)

    # 群聊严禁写入
    assert (
        record_hesitated_unsent_draft(
            data_dir=tmp_path,
            subject_id="sub_1",
            is_group=True,
            text="睡了吗？",
            reason_unsent="处于勿扰时段",
            purge_open=False,
            now=now,
        )
        is None
    )
    # purge_open=True 严禁写入
    assert (
        record_hesitated_unsent_draft(
            data_dir=tmp_path,
            subject_id="sub_1",
            is_group=False,
            text="睡了吗？",
            reason_unsent="处于勿扰时段",
            purge_open=True,
            now=now,
        )
        is None
    )
    assert UnsentDraftStore(tmp_path / UNSENT_DRAFTS_FILENAME).list_drafts(subject_id="sub_1", now=now) == []

    # 私聊且 purge_open=False 正常落草稿
    draft = record_hesitated_unsent_draft(
        data_dir=tmp_path,
        subject_id="sub_1",
        is_group=False,
        text="突然想起你明天面试，本来想给你加油来着。",
        reason_unsent="处于勿扰时段（23:00-08:00）",
        purge_open=False,
        now=now,
    )
    assert draft is not None
    saved = UnsentDraftStore(tmp_path / UNSENT_DRAFTS_FILENAME).list_drafts(subject_id="sub_1", now=now)
    assert len(saved) == 1
    assert saved[0].text == draft.text


def test_attach_channel_sticker_respects_platform_matrix(tmp_path: Path) -> None:
    store = StickerStore(tmp_path / STICKERS_FILENAME)
    store.add_sticker(
        label="开心转圈",
        emotion="happy",
        image_url="https://example.com/happy.png",
        mime_type="image/png",
    )

    # 支持表情包的平台（web / onebot）应返回表情包字典
    web_sticker = attach_channel_sticker(data_dir=tmp_path, channel="web", mood_label="开心")
    assert web_sticker is not None
    assert web_sticker["emotion"] == "happy"
    assert web_sticker["label"] == "开心转圈"

    onebot_sticker = attach_channel_sticker(data_dir=tmp_path, channel="onebot", mood_label="happy")
    assert onebot_sticker is not None

    # 不支持表情包的平台（qqbot / bilibili）严格返回 None
    assert attach_channel_sticker(data_dir=tmp_path, channel="qqbot", mood_label="开心") is None
    assert attach_channel_sticker(data_dir=tmp_path, channel="bilibili", mood_label="happy") is None


# ---------------------------------------------------------------------------
# PH-C5: 自然表达节律（cadence.plan_delivery_chunks）
# ---------------------------------------------------------------------------


def test_plan_delivery_chunks_edge_cases_and_boundaries() -> None:
    # 空文本 → []
    assert plan_delivery_chunks("") == []
    assert plan_delivery_chunks("   \n\t ") == []

    # 极短句（<= 18 字）→ 单条直发
    short = plan_delivery_chunks("好的呀！晚点聊。")
    assert short == [DeliveryChunk(text="好的呀！晚点聊。", delay_ms=0)]

    # 不支持多气泡的平台 → 始终单条直发
    sample = "今天下雨了呢，出门记得带伞呀！顺便买杯热饮暖暖手吧？晚上回来再聊！"
    single = plan_delivery_chunks(sample, supports_multi_bubble=False)
    assert single == [DeliveryChunk(text=sample, delay_ms=0)]

    # 包含代码块 → 不拆分
    code_reply = "给你写好啦。\n```python\nprint('hello')\n```\n你直接跑就行。"
    assert plan_delivery_chunks(code_reply) == [DeliveryChunk(text=code_reply, delay_ms=0)]

    # 包含 Markdown 列表 / 标题 → 不拆分
    list_reply = "明天出门前记得检查：\n- 简历打印两份\n- 身份证和充电宝\n- 提前半小时出发"
    assert plan_delivery_chunks(list_reply) == [DeliveryChunk(text=list_reply, delay_ms=0)]

    heading_reply = "# 复习计划\n先看重点章节。然后再刷两道题。"
    assert plan_delivery_chunks(heading_reply) == [DeliveryChunk(text=heading_reply, delay_ms=0)]


def test_plan_delivery_chunks_splits_natural_speech_with_delay_cap() -> None:
    speech = "今天外面风好大呀，刚买完热牛奶差点被吹跑！你晚上想吃点什么热乎的呢？一会儿聊完早点歇着吧～"
    chunks = plan_delivery_chunks(speech, social_battery=0.8, arousal=0.4, supports_multi_bubble=True)
    assert 2 <= len(chunks) <= MAX_CHUNKS
    assert all(chunk.text.strip() for chunk in chunks)
    assert chunks[0].delay_ms == 0
    assert all(chunk.delay_ms > 0 for chunk in chunks[1:])
    assert sum(chunk.delay_ms for chunk in chunks) <= MAX_TOTAL_DELAY_MS

    # 超过 3 句的长口语应归并至 <= 3 条且严格满足延迟上限
    long_speech = (
        "第一句先跟你说个好玩的事。"
        "第二句我刚刚在楼下看见一只橘猫！"
        "第三句它居然跟着我走了半条街。"
        "第四句可惜我包里没带猫条，只好拍了张照。"
        "第五句下次路过一定提前备着小零食！"
    )
    long_chunks = plan_delivery_chunks(long_speech, social_battery=0.1, arousal=0.0)
    assert 2 <= len(long_chunks) <= MAX_CHUNKS
    assert long_chunks[0].delay_ms == 0
    assert sum(chunk.delay_ms for chunk in long_chunks) <= MAX_TOTAL_DELAY_MS

    # 低电量比高电量略慢，高唤醒比低唤醒略快
    high_bat = plan_delivery_chunks(speech, social_battery=0.95, arousal=0.4)
    low_bat = plan_delivery_chunks(speech, social_battery=0.15, arousal=0.4)
    assert sum(c.delay_ms for c in low_bat) > sum(c.delay_ms for c in high_bat)

    low_arousal = plan_delivery_chunks(speech, social_battery=0.8, arousal=0.1)
    high_arousal = plan_delivery_chunks(speech, social_battery=0.8, arousal=0.9)
    assert sum(c.delay_ms for c in high_arousal) < sum(c.delay_ms for c in low_arousal)



@pytest.mark.parametrize("when,count", [("明天", 0), ("后天", 1), ("后天下午", 0)])
async def test_loop_resolution_only_closes_the_applicable_date(tmp_path, when, count):
    async def observe(text):
        return await run_post_turn_metabolism(
            session=None, data_dir=tmp_path, actor_id="a", subject_id="p",
            user_text=text, reply_text="", is_group=False, purge_open=False,
            now=datetime(2026, 11, 29, 14, 0, tzinfo=UTC),
        )

    assert (await observe("我后天上午十点考试。")).loops_opened == 1
    result = await observe(f"{when}的考试取消了。")
    assert not result.errors and result.loops_resolved == count


@pytest.mark.parametrize("length", [80, 81, 300, 470])
async def test_loop_event_matches_beyond_the_display_title(tmp_path, length):
    now = datetime(2026, 11, 29, 14, 0, tzinfo=UTC)

    async def observe(text):
        return await run_post_turn_metabolism(
            session=None, data_dir=tmp_path, actor_id="a", subject_id="p",
            user_text=text, reply_text="", is_group=False, purge_open=False, now=now,
        )

    shared = "我明天" + "沿着校道走" * (length // 5)
    assert (await observe(shared + "去参加考试。")).loops_opened == 1
    assert (await observe(shared + "去参加比赛。")).loops_opened == 1
    assert (await observe(shared + "去参加考试。")).loops_opened == 0
    assert (await observe("明天的考试取消了。")).loops_resolved == 1
    loops = OpenLoopStore(tmp_path / OPEN_LOOPS_FILENAME).list_loops(now=now)
    assert [(item.event_kind, item.state) for item in loops] == [("考试", "resolved"), ("比赛", "open")]


@pytest.mark.parametrize("event,report", [
    ("答辩", "答辩没过。我现在不想听建议，先陪我坐一会儿吧。"),
    ("答辩", "我的答辩未通过。"),
    ("考试", "这次考试没及格。"),
    ("面试", "我面试没有通过。"),
    ("面试", "面试过了。"),
])
async def test_reported_result_only_finishes_an_applicable_event(tmp_path, event, report):
    monday = datetime(2027, 1, 4, 9, tzinfo=UTC)

    async def observe(text, now):
        result = await run_post_turn_metabolism(
            session=None, data_dir=tmp_path, actor_id="a", subject_id="p",
            user_text=text, reply_text="", is_group=False, purge_open=False, now=now,
        )
        assert not result.errors
        return result

    assert (await observe(f"我周三要{event}了。", monday)).loops_opened == 1
    assert (await observe(report, monday)).loops_resolved == 0
    wednesday = monday + timedelta(days=2, hours=5)
    assert (await observe(report, wednesday)).loops_resolved == 1
    assert (await observe(report, wednesday)).loops_resolved == 0
    row, = OpenLoopStore(tmp_path / OPEN_LOOPS_FILENAME).list_loops(now=wednesday)
    assert row.state == "resolved" and row.outcome_note == report.split("。")[0]


@pytest.mark.parametrize("text", [
    "要是答辩没过就糟了。", "我担心答辩没过。", "她答辩没过。", "答辩没过吗？",
    "答辩没过几天就要考试。", "他问我，答辩没过？", "“答辩没过”是台词。",
    "答辩还没过。", "我没说答辩没过。", "考试没过。",
])
async def test_uncertain_or_unrelated_reports_leave_a_concern_open(tmp_path, text):
    now = datetime(2027, 1, 6, 10, tzinfo=UTC)

    async def observe(line):
        return await run_post_turn_metabolism(
            session=None, data_dir=tmp_path, actor_id="a", subject_id="p",
            user_text=line, reply_text="", is_group=False, purge_open=False, now=now,
        )

    assert (await observe("我今天答辩。")).loops_opened == 1
    assert (await observe(text)).loops_resolved == 0
    assert (await observe("我今天下午答辩。")).loops_opened == 1
    assert (await observe("答辩没过。")).loops_resolved == 0


async def test_loop_ambiguous_cancellation_keeps_both_exams(tmp_path):
    async def observe(text):
        return await run_post_turn_metabolism(
            session=None, data_dir=tmp_path, actor_id="a", subject_id="p",
            user_text=text, reply_text="", is_group=False, purge_open=False,
            now=datetime(2026, 11, 29, 14, 0, tzinfo=UTC),
        )

    assert (await observe("我明天上午考试。明天下午考试。")).loops_opened == 2
    assert (await observe("明天的考试取消了。")).loops_resolved == 0
    assert (await observe("明天上午的考试取消了。")).loops_resolved == 1
