from concurrent.futures import ThreadPoolExecutor
from datetime import UTC, datetime, timedelta

import pytest

from ling.domains.agenda.prompt_templates import (
    SCHEDULE_SYSTEM_PREFIX,
    build_schedule_generation_prompt,
)
from ling.domains.world.open_loops import (
    OpenLoop,
    OpenLoopStore,
    extract_user_loops_from_turn,
    render_open_loops_context,
    select_loops_for_context,
    user_loop_changes,
)

NOW = datetime(2026, 11, 29, 12, tzinfo=UTC)


def _loop(loop_id, **changes):
    fields = dict(
        owner="user", subject_id="subject-a", visibility="subject_private", title=loop_id,
        context_note="", expected_at=None, expires_at=NOW + timedelta(days=7),
        created_at=NOW, updated_at=NOW,
    )
    fields.update(changes)
    return OpenLoop(loop_id=loop_id, **fields)


def test_context_gates_privacy_cooldown_expiry_and_purge(tmp_path):
    store = OpenLoopStore(tmp_path / "open_loops.json")
    for loop in (
        _loop("private"),
        _loop("other-private", subject_id="subject-b"),
        _loop("shared", visibility="group_scope"),
        _loop("other-shared", subject_id="subject-b", visibility="group_scope"),
        _loop("cooled"),
        _loop("expires-now", expires_at=NOW),
        _loop("expires-next", expires_at=NOW + timedelta(seconds=1)),
        _loop("closed", state="resolved"),
        _loop("retracted", state="retracted"),
        _loop("actor", owner="actor", subject_id=None, visibility="actor_private"),
    ):
        store.add_loop(loop)

    def selected(*, subject_id="subject-a", is_group=False, purge_open=False):
        return {loop.loop_id for loop in select_loops_for_context(
            store, subject_id=subject_id, is_group=is_group, purge_open=purge_open, now=NOW, max_user=10,
        )}

    assert store.mark_mentioned("cooled", now=NOW).state == "mentioned"
    assert selected() == {"private", "shared", "cooled", "expires-next", "actor"}
    assert store.mark_mentioned("cooled", now=NOW).mention_count == 2
    assert selected() == {"private", "shared", "expires-next", "actor"}
    assert selected(is_group=True) == {"shared", "actor"}
    assert selected(subject_id="subject-b") == {"other-private", "other-shared", "actor"}
    assert selected(purge_open=True) == set()
    assert select_loops_for_context(None, subject_id="subject-a", is_group=False, purge_open=True) == []
    assert {loop.loop_id: loop.state for loop in store.list_loops(now=NOW)}["expires-now"] == "expired"


def test_context_prefers_due_window_boundaries_and_caps_actor_arcs(tmp_path):
    store = OpenLoopStore(tmp_path / "open_loops.json")
    for name, offset in (("soon", 12), ("just-past", -48), ("too-early", 13), ("too-late", -49)):
        store.add_loop(_loop(name, expected_at=NOW + timedelta(hours=offset)))
    store.add_loop(_loop("undated", updated_at=NOW + timedelta(hours=1)))
    for name, hours in (("older-arc", -1), ("current-arc", 0)):
        store.add_loop(_loop(
            name, owner="actor", subject_id=None, visibility="actor_private", updated_at=NOW + timedelta(hours=hours),
        ))
    result = select_loops_for_context(store, subject_id="subject-a", is_group=False, now=NOW)
    assert [loop.loop_id for loop in result] == ["soon", "just-past", "current-arc"]


def test_remembered_first_person_belongs_to_the_speaker_only():
    own = _loop("我想再画一张", owner="actor", subject_id=None, visibility="actor_private")
    user = _loop("我周三要答辩了")
    prompt = render_open_loops_context([user, own])
    remembered, plan = prompt.splitlines()[-2:]
    assert "对方" in remembered and user.title in remembered
    assert "对方" not in plan and own.title in plan


def test_actor_arc_steps_round_trip_and_resolve(tmp_path):
    path = tmp_path / "open_loops.json"
    store = OpenLoopStore(path)
    arc = _loop("水彩练习", owner="actor", visibility="actor_private", subject_id=None)
    store.add_loop(arc)
    store.add_loop(_loop("面试"))
    assert store.advance_actor_arc("面试", "不能改用户线头", now=NOW) is None
    store.advance_actor_arc(arc.loop_id, "第一天画色卡", now=NOW)
    other_handle = OpenLoopStore(path)
    other_handle.advance_actor_arc(arc.loop_id, "第二天画树影", now=NOW + timedelta(days=1))
    other_handle.advance_actor_arc(arc.loop_id, "第二天画树影", now=NOW + timedelta(days=1))
    store.add_loop(arc)

    result = store.list_loops(now=NOW + timedelta(days=1))
    persisted = next(loop for loop in result if loop.loop_id == arc.loop_id)
    assert persisted.progress_steps == ["第一天画色卡", "第二天画树影"]
    assert persisted.updated_at == NOW + timedelta(days=1)
    assert render_open_loops_context([persisted]) == (
        "你心底记挂着的近况（聊到顺口时自然提起，不必生硬盘问）\n- 水彩练习：第二天画树影"
    )
    assert render_open_loops_context([]) == ""
    resolved = store.resolve_loop(arc.loop_id, "完成第一幅水彩", now=NOW + timedelta(days=2))
    assert (resolved.state, resolved.outcome_note) == ("resolved", "完成第一幅水彩")
    assert store.advance_actor_arc(arc.loop_id, "补写", now=NOW + timedelta(days=2)) is None


def test_retract_subject_loops_removes_notes_and_preserves_other_audiences(tmp_path):
    store = OpenLoopStore(tmp_path / "open_loops.json")
    store.add_loop(_loop("first", title="面试", context_note="私聊内容", source_event_ids=["event-a"], state="resolved"))
    store.add_loop(_loop("second", subject_id="subject-b"))
    store.add_loop(_loop("arc", owner="actor", subject_id=None, visibility="actor_private"))
    assert store.retract_subject_loops("subject-a", now=NOW) == 1
    assert store.retract_subject_loops("subject-a", now=NOW) == 0
    first, second, arc = store.list_loops(now=NOW)
    assert (first.state, first.title, first.context_note, first.source_event_ids) == ("retracted", "已撤回", "", [])
    assert (second.state, arc.state) == ("open", "open")


def test_concurrent_store_instances_preserve_writes(tmp_path):
    path = tmp_path / "open_loops.json"

    def add(index):
        OpenLoopStore(path).add_loop(_loop(f"loop-{index}"))

    with ThreadPoolExecutor(max_workers=4) as pool:
        list(pool.map(add, range(8)))
    assert {loop.loop_id for loop in OpenLoopStore(path).list_loops(now=NOW)} == {f"loop-{index}" for index in range(8)}


def test_failed_atomic_replace_preserves_previous_store(tmp_path, monkeypatch):
    from ling.domains.world import diary

    path = tmp_path / "open_loops.json"
    store = OpenLoopStore(path)
    store.add_loop(_loop("original"))
    previous = path.read_bytes()

    def fail_replace(*args):
        raise OSError("模拟原子替换失败")

    monkeypatch.setattr(diary.os, "replace", fail_replace)
    with pytest.raises(OSError, match="模拟原子替换失败"):
        store.add_loop(_loop("new"))
    assert path.read_bytes() == previous
    assert [loop.loop_id for loop in store.list_loops(now=NOW)] == ["original"]
    assert list(tmp_path.glob("*.tmp")) == []


@pytest.mark.parametrize(("own", "other", "expected_at"), [
    ("我周五下午四点要面试", "我朋友周五下午四点要面试", datetime(2026, 12, 4, 16, tzinfo=UTC)),
    ("我明天下午3点要面试", "我同事说明天下午3点要面试", datetime(2026, 11, 30, 15, tzinfo=UTC)),
    ("我下周体检", "她下周体检", None),
    ("我最近感冒了", "我室友最近感冒了", None),
    ("在赶一个上线", "我同事这几天在赶一个上线", None),
    ("还不知道考试结果", "我朋友说，他还不知道考试结果", None),
    ("我准备去看医生", "听说她准备去看医生", None),
])
def test_extracts_anchored_or_unfinished_personal_events(own, other, expected_at):
    [candidate] = extract_user_loops_from_turn(own, now=NOW)
    assert candidate["title"] == own
    assert candidate["expected_at"] == expected_at
    assert candidate["expires_at"] > (expected_at or NOW)
    assert extract_user_loops_from_turn(other, now=NOW) == []


def test_extract_ignores_chitchat_completed_questions_and_duplicates():
    assert len(extract_user_loops_from_turn("你好！我明天考试，明天考试", now=NOW)) == 1
    assert extract_user_loops_from_turn("你好，最近怎么样？我感冒已经好了。明天不用面试。", now=NOW) == []
    assert extract_user_loops_from_turn("明天要考试吗？", now=NOW) == []
    assert extract_user_loops_from_turn("感冒还没好", now=NOW)


@pytest.mark.parametrize(("own", "excluded"), [
    ("他很忙，我明天要面试", "我朋友说，我明天要面试"),
    ("我明天要面试", "我朋友说：‘今天很累。我明天要面试。等我消息。’"),
    ("他说，他准备面试，不过我明天要面试", "你的朋友明天要面试"),
    ("他说明天要面试，我下周体检", "他的同事下周体检"),
    ("昨天的面试还没出结果", "我明天不面试"),
    ("明天要面试", "明天没面试"),
    ("我最近感冒了", "我去年感冒了"),
    ("我明天面试，还在准备", "我明天面试，不过临时取消了"),
])
def test_extract_distinguishes_reports_past_and_cancelled_events(own, excluded):
    assert len(extract_user_loops_from_turn(own, now=NOW)) == 1
    assert extract_user_loops_from_turn(excluded, now=NOW) == []


@pytest.mark.parametrize("scene", [
    "我在戏里明天要约会", "剧本里我周三要答辩", "故事里答辩过了", "旁白说，明天要答辩",
    "演一个店主，我明天要约会", "改这句台词：我明天要约会", "对白是，我取消了明天的约会",
    "台词改成我明天要约会", "帮我改这句台词 我明天要约会", "改台词，我明天要约会",
    "剧本里我明天有场演出", "台词是我明天有场cosplay比赛",
])
def test_scene_neither_schedules_nor_resolves_personal_events(scene):
    assert user_loop_changes(scene, now=NOW) == ([], set())


@pytest.mark.parametrize(("line", "event"), [
    ("戏里我明天要去约会，戏外我明天要面试", "面试"),
    ("我明天要约会，剧本里约会取消了", "约会"),
    ("明天的演出我要背台词", "演出"),
    ("我明天的演出要扮演医生", "演出"),
    ("我明天有场cosplay比赛", "比赛"),
    ("我的爱好是角色扮演，明天有比赛", "比赛"),
])
def test_own_plans_survive_talk_about_the_play(line, event):
    [opened], closed = user_loop_changes(line, now=NOW)
    assert event in opened["title"]
    assert not closed


@pytest.mark.parametrize(("line", "kind"), [
    ("答辩没过。我现在不想听建议，先陪我坐一会儿吧。", "答辩"),
    ("我面试没有通过", "面试"), ("这次的考试未通过", "考试"), ("我的答辩没通过", "答辩"),
])
def test_reported_failure_closes_the_past_event_not_a_future_one(line, kind):
    opened, closed = user_loop_changes(line, now=NOW)
    assert not opened
    [result] = closed
    assert result.matches(kind, None)
    assert result.matches(kind, NOW - timedelta(days=1))
    assert not result.matches(kind, NOW + timedelta(days=1))
    assert not result.matches("约会", NOW)


@pytest.mark.parametrize("line", [
    "我担心答辩没过", "答辩还没过", "答辩没过怎么办", "如果答辩没过", "答辩没过？",
    "我朋友的答辩没过", "小林答辩没过", "答辩没过几天", "戏里我答辩没过", "他说，答辩没过",
    "台词是「答辩没过」", "听说面试没过", "考试没过吧", "上次考试没过",
])
def test_unsure_or_someone_elses_outcome_never_resolves_the_users_event(line):
    assert not user_loop_changes(line, now=NOW)[1]


def test_failed_morning_exam_does_not_resolve_the_afternoon_or_another_day():
    opened, closed = user_loop_changes("今天上午的考试没过", now=NOW)
    assert not opened
    [outcome] = closed
    assert outcome.matches("考试", NOW.replace(hour=9))
    assert not outcome.matches("考试", NOW.replace(hour=15))
    assert not outcome.matches("考试", NOW.replace(hour=9) - timedelta(days=1))


def test_schedule_arcs_extend_only_dynamic_tail():
    params = dict(persona_summary="插画师", local_date="2026-11-30", recent_highlights="去旧书店")
    original = build_schedule_generation_prompt(**params)
    extended = build_schedule_generation_prompt(**params, active_arcs=(" 继续画树影 ", "   ", "找纸张"))
    assert extended.startswith(SCHEDULE_SYSTEM_PREFIX)
    assert original.startswith(SCHEDULE_SYSTEM_PREFIX)
    assert extended.startswith(original.removesuffix("JSON："))
    assert extended.endswith("- 继续画树影\n- 找纸张\nJSON：")
    assert "继续画树影" not in original
    assert build_schedule_generation_prompt(**params, active_arcs=("   ",)) == original
