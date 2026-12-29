"""Exercise the post-turn, next-prompt, and model-request boundaries."""

from __future__ import annotations

import asyncio
import json
from contextlib import asynccontextmanager, suppress
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from ling.capabilities.tools import CLOCK_NOW_TOOL_ID, build_default_registry
from ling.contracts.v1 import Origin, Visibility
from ling.domains.agenda import replan
from ling.domains.awareness.service import IsolationMode
from ling.domains.conversation.service import ConversationService
from ling.domains.memory import purge
from ling.domains.memory.extract import gate, parse_candidates
from ling.domains.memory.service import MemoryHit, MemoryService, RecallResult
from ling.domains.relationship import continuity
from ling.infra.models import Window
from ling.kernel import living_hooks, reflection, turn
from ling.kernel.audience import AudienceSnapshot
from ling.kernel.context import ContextCompiler
from ling.kernel.living_hooks import run_post_turn_metabolism
from ling.kernel.self_view import SelfFragment, SelfView, SelfViewBuilder
from ling.kernel.tool_view import EmergencyStopRegistry
from ling.models.router import ModelRouter
from ling.ports.config import EffectiveConfig, ProfileBinding, ProviderConfig
from ling.ports.model import ChatMessageIn, ModelChunk, ToolCall
from tests.unit.test_context_prompt_optimization import ACTOR, SUBJECT, WINDOW
from tests.unit.test_context_prompt_optimization import inputs as inputs_fixture

inputs = inputs_fixture


def _prompt(compiled):
    return "\n".join(message.content for message in compiled.messages if message.role == "system")


@pytest.fixture
def post_turn(inputs):
    async def post(*, reply_text="", user_text="说说近况吧", is_group=False, **options):
        return await run_post_turn_metabolism(
            session=None, data_dir=inputs.data_dir, actor_id=ACTOR, subject_id=SUBJECT,
            user_text=user_text, reply_text=reply_text, is_group=is_group,
            now=inputs.clock, purge_open=options.pop("purge_open", False), **options,
        )

    return post


async def test_self_canon_is_written_and_compiled_without_ungranted_agenda(inputs, post_turn, monkeypatch):
    private = "我中午吃了拉面"
    public = "我比较喜欢喝拿铁"
    assert private not in _prompt(await inputs.compile())
    assert (await post_turn(reply_text=private + "。")).self_canon_added == 1
    assert (await post_turn(reply_text=private + "。")).self_canon_added == 0
    assert (await post_turn(reply_text=public + "。", is_group=True)).self_canon_added == 1
    assert (await post_turn(reply_text="我今天吃了咖喱饭。", purge_open=True)).self_canon_added == 0
    assert (await post_turn(reply_text="   ")).self_canon_added == 0

    agenda = SelfFragment("中午吃米饭", "agenda", Origin.simulated, Visibility.subject_private)
    monkeypatch.setattr(SelfViewBuilder, "build", AsyncMock(return_value=SelfView([agenda])))
    compiled = await inputs.compile()
    assert any(c.lane == "self_state" and private in c.text for c in compiled.contributions)
    dm_prompt = _prompt(compiled)
    assert private in dm_prompt and public in dm_prompt
    # Even a legacy producer cannot smuggle a private calendar row through a summary.
    assert "日程对账提醒" not in dm_prompt and "餐食内容冲突" not in dm_prompt
    assert agenda.text not in dm_prompt and "agenda" not in compiled.meta["self_view_sources"]
    assert "咖喱饭" not in dm_prompt

    async def compile_for(subject_id, *, is_group):
        visibility = "group_scope" if is_group else "subject_private"
        window = Window(
            id=WINDOW, visibility=visibility, channel="qqbot", actor_id=ACTOR, subject_id=subject_id,
            archived=False, origin_status="known", origin_scope="qqbot", origin_instance_id="default",
            platform_account_ref="test-app",
        )
        monkeypatch.setattr(ConversationService, "get_window_for_turn", AsyncMock(return_value=window))
        snapshot = AudienceSnapshot(
            subject_id, WINDOW, visibility, IsolationMode.per_window, 1, is_group, inputs.clock,
        )
        monkeypatch.setattr(AudienceSnapshot, "freeze", AsyncMock(return_value=snapshot))
        # Dialogue policy and conversation history must see the same audience.
        inputs.session.get = AsyncMock(
            side_effect=lambda model, key, **_: window if model is Window and key == WINDOW else None,
        )
        return _prompt(await ContextCompiler(inputs.session, data_dir=inputs.data_dir).compile(
            subject_id=subject_id, window_id=WINDOW, user_text="今天有什么新鲜事？", is_group=is_group,
            user_sender_name="测试发言人",
        ))

    group_prompt = await compile_for(SUBJECT, is_group=True)
    assert public in group_prompt and private not in group_prompt
    assert "日程对账提醒" not in group_prompt and agenda.text not in group_prompt
    other_prompt = await compile_for("another-subject", is_group=False)
    assert public in other_prompt and private not in other_prompt


def test_extraction_uses_the_originating_clause_of_each_candidate():
    values = [
        ("works_at", "上海"), ("works_at", "深圳"), ("name", "雨声"),
        ("health", "头疼"), ("ongoing_project", "制陶"), ("likes", "冲浪"),
        ("likes", "手冲咖啡"),
    ]
    candidates = parse_candidates(json.dumps([
        {"slot": slot, "value": value, "attribution": "user"} for slot, value in values
    ]))
    result = gate(
        candidates,
        user_text=(
            "我朋友说他在上海工作。我在深圳工作。假设我是雨声。"
            "我有点头疼。我以后想学制陶。据说，他喜欢冲浪。我喜欢手冲咖啡。"
        ),
    )
    assert {item.value for item in result.accepted} == {"深圳", "手冲咖啡"}
    rejects = {item.value: reason for item, reason in result.rejected}
    assert rejects == {
        "上海": "原话是他人情况，不写成用户事实",
        "雨声": "role_play", "头疼": "temporary_state",
        "制陶": "unfulfilled_intent", "冲浪": "reported_speech",
    }
    assert not gate(candidates[:1], user_text="我朋友说，我在上海工作。").accepted
    assert not gate(candidates[:1], user_text="假设我是编辑，我在上海工作。").accepted


async def test_recall_budget_abandons_slow_retrieval_and_leaves_metadata(inputs, monkeypatch):
    query = "聊聊航海展的近况？"
    fast = await inputs.compile(query, recall_timeout_seconds=1)
    assert "上周参观了航海展" in _prompt(fast)
    assert fast.meta.get("recall_budget_tripped") is not True

    started, cancelled = asyncio.Event(), asyncio.Event()
    release_cleanup, cleanup_finished = asyncio.Event(), asyncio.Event()

    async def slow_recall(*args, **kwargs):
        started.set()
        try:
            await asyncio.Future()
        finally:
            cancelled.set()
            await release_cleanup.wait()
            cleanup_finished.set()

    monkeypatch.setattr(MemoryService, "recall", slow_recall)
    compiling = asyncio.create_task(inputs.compile(query, recall_timeout_seconds=0.025))
    try:
        done, _ = await asyncio.wait({compiling}, timeout=1)
        assert compiling in done, "recall cleanup held up the prompt"
        compiled = compiling.result()
        await asyncio.wait_for(cancelled.wait(), timeout=1)
        assert started.is_set() and not cleanup_finished.is_set()
    finally:
        release_cleanup.set()
        if cancelled.is_set():
            await asyncio.wait_for(cleanup_finished.wait(), timeout=1)
        if not compiling.done():
            compiling.cancel()
            with suppress(asyncio.CancelledError):
                await compiling
    assert compiled.meta["recall_budget_tripped"] is True
    assert compiled.memory_ids == [] and "上周参观了航海展" not in _prompt(compiled)
    assert compiled.messages[-1].content == query


async def test_mention_reaction_demotes_only_the_recalled_key(inputs, post_turn, monkeypatch):
    sensitive = "上周参观了航海展"
    uncertain = "最近在练习胶片摄影"
    hits = [
        MemoryHit(key, "assertion", text, Origin.user_statement, Visibility.subject_private,
                  confidence, [f"message:{key}"], 1.0, None)
        for key, text, confidence in [("sensitive", sensitive, 0.95), ("other", uncertain, 0.6)]
    ]
    monkeypatch.setattr(MemoryService, "recall", AsyncMock(side_effect=lambda **kw: RecallResult(hits[:])))
    query = "周末可以安排些什么？"
    before = _prompt(await inputs.compile(query))
    assert sensitive in before and uncertain in before and "试探口吻" not in before

    await post_turn(user_text="别提这件事了", recalled_keys=["sensitive"], purge_open=True)
    assert sensitive in _prompt(await inputs.compile(query))
    await post_turn(user_text="好尴尬", recalled_keys=["sensitive", "sensitive"])
    demoted = _prompt(await inputs.compile(query))
    assert sensitive + "（少主动提及）" in demoted
    await post_turn(user_text="别提这件事了", recalled_keys=["sensitive"])
    after = await inputs.compile(query)
    assert after.memory_ids == ["other"]
    assert sensitive not in _prompt(after) and uncertain in _prompt(after)
    assert sensitive in _prompt(await inputs.compile("我以前去过什么展览？"))
    assert sensitive not in _prompt(await inputs.compile("那次展览以前很热闹。"))


@pytest.mark.parametrize("first_person", [True, False])
async def test_current_question_only_restores_its_own_slot_without_prescribing_tone(
    inputs, post_turn, monkeypatch, first_person,
):
    birthday = "我的生日是三月十五日。" if first_person else "用户的生日：三月十五日"
    hits = [
        MemoryHit(key, "assertion", text, Origin.user_statement, Visibility.subject_private,
                  0.95, [f"message:{key}"], 1.0, None, fact_slot=key)
        for key, text in [("birthday", birthday), ("name", "用户名字是雪线")]
    ]
    monkeypatch.setattr(MemoryService, "recall", AsyncMock(side_effect=lambda **kw: RecallResult(hits[:])))
    await post_turn(user_text="别提这件事了", recalled_keys=["birthday", "name"])
    assert not (await inputs.compile("周末可以安排些什么？")).memory_ids
    asked = await inputs.compile("我生日几号？")
    assert asked.memory_ids == ["birthday"]
    assert birthday in _prompt(asked) and "试探口吻" not in _prompt(asked)


async def test_tone_only_memory_is_marked_unless_the_user_asks(inputs, post_turn, monkeypatch):
    # 连续两次尴尬：direct -> soft_echo -> tone_only。tone_only 原来没人消费，
    # 置信度 0.95 的这条会照样排进「记得的事」被直接说出来。
    sensitive = "上周参观了航海展"
    hits = [
        MemoryHit("sensitive", "assertion", sensitive, Origin.user_statement, Visibility.subject_private,
                  0.95, ["message:sensitive"], 1.0, None),
    ]
    monkeypatch.setattr(MemoryService, "recall", AsyncMock(side_effect=lambda **kw: RecallResult(hits[:])))
    query = "周末可以安排些什么？"
    tone_hint = "仅作语气参考（不要直接提及）："
    tentative_hint = sensitive + "（少主动提及）"

    assert sensitive in _prompt(await inputs.compile(query))
    await post_turn(user_text="好尴尬", recalled_keys=["sensitive"])
    assert tentative_hint in _prompt(await inputs.compile(query))
    await post_turn(user_text="好尴尬", recalled_keys=["sensitive"])
    toned = await inputs.compile(query)
    assert toned.memory_ids == ["sensitive"]
    toned_prompt = _prompt(toned)
    assert tone_hint in toned_prompt and tentative_hint not in toned_prompt and sensitive in toned_prompt
    assert "对方不想被提起" not in toned_prompt
    assert "记得的事：" not in toned_prompt
    assert "仅作语气参考（不要直接提及）：" in toned_prompt
    asked = _prompt(await inputs.compile("我以前去过什么展览？"))
    assert tentative_hint in asked and tone_hint not in asked


async def test_tone_only_is_separated_from_remembered_section_and_holds_at_low_confidence(
    inputs, post_turn, monkeypatch,
):
    normal = "周末喜欢手冲咖啡"
    sensitive = "上周参观了航海展"
    low_conf_sensitive = "以前在海边丢过相机"
    hits = [
        MemoryHit("normal", "assertion", normal, Origin.user_statement, Visibility.subject_private,
                  0.95, ["message:normal"], 1.0, None),
        MemoryHit("sensitive", "assertion", sensitive, Origin.user_statement, Visibility.subject_private,
                  0.95, ["message:sensitive"], 1.0, None),
        MemoryHit("low-sensitive", "assertion", low_conf_sensitive, Origin.user_statement,
                  Visibility.subject_private, 0.25, ["message:low-sensitive"], 1.0, None),
    ]
    monkeypatch.setattr(MemoryService, "recall", AsyncMock(side_effect=lambda **kw: RecallResult(hits[:])))
    # 两次负向反应将 sensitive 与 low-sensitive 降权到 tone_only，normal 保持 direct
    await post_turn(user_text="好尴尬", recalled_keys=["sensitive", "low-sensitive"])
    await post_turn(user_text="好尴尬", recalled_keys=["sensitive", "low-sensitive"])

    compiled = await inputs.compile("周末可以安排些什么？")
    prompt = _prompt(compiled)
    remembered_header = "记得的事："
    tone_header = "仅作语气参考（不要直接提及）："
    assert remembered_header in prompt
    assert tone_header in prompt
    assert "模糊的印象" not in prompt

    remembered_block = prompt.split(remembered_header, 1)[1].split("\n\n", 1)[0]
    tone_block = prompt.split(tone_header, 1)[1].split("\n\n", 1)[0]
    assert normal in remembered_block
    assert sensitive not in remembered_block
    assert low_conf_sensitive not in remembered_block
    assert f"- {sensitive}" in tone_block
    assert f"- {low_conf_sensitive}" in tone_block


async def test_conflicting_assertions_stay_in_the_conflict_section(inputs, monkeypatch):
    hits = [
        MemoryHit(slot, "assertion", text, Origin.user_statement, Visibility.subject_private,
                  confidence, [f"message:{slot}"], 1.0, None, fact_slot=slot)
        for slot, text, confidence in [
            ("likes", "用户喜欢 手冲咖啡", 0.7),
            ("dislikes", "用户不喜欢 手冲咖啡", 0.95),
        ]
    ]
    monkeypatch.setattr(MemoryService, "recall", AsyncMock(return_value=RecallResult(hits)))
    compiled = await inputs.compile("一起聊聊手冲咖啡？")
    assert compiled.memory_ids == ["likes", "dislikes"]
    assert (
        "记录存在矛盾（需要时向对方确认）：\n"
        "- 用户喜欢 手冲咖啡\n"
        "- 用户不喜欢 手冲咖啡"
    ) in _prompt(compiled)


async def test_turn_records_recall_for_the_next_reaction(inputs, post_turn, monkeypatch):
    from ling.kernel.living_effects import _feedback

    # Finalization records the event. The living-effects consumer handles the
    # original input and the confirmed reply after commit, in separate steps.
    window = await inputs.session.get(Window, WINDOW)
    window.channel, window.origin_status = "web", "not_applicable"
    window.origin_scope = window.origin_instance_id = window.platform_account_ref = None
    first = await inputs.compile()
    assert first.memory_ids == ["memory-test"]
    assert "上周参观了航海展" in _prompt(first)
    session = inputs.session
    session.add = lambda event: None
    session.flush = AsyncMock()
    monkeypatch.setattr(ConversationService, "add_message", AsyncMock(return_value=None))
    monkeypatch.setattr(ConversationService, "set_turn_state", AsyncMock())
    monkeypatch.setattr(ConversationService, "correct_handled_for_turn", AsyncMock())
    monkeypatch.setattr(purge, "current_generation", AsyncMock(return_value=0))
    monkeypatch.setattr(turn, "has_open_purge", AsyncMock(return_value=False))
    monkeypatch.setattr(replan, "note_schedule_proposal", AsyncMock())
    monkeypatch.setattr(continuity, "reply_boundaries", AsyncMock(return_value=[]))
    monkeypatch.setattr(living_hooks, "scan_subject_conflicts", AsyncMock(return_value=[]))
    # The fixture has no published settings or turn rows. Exercise recall
    # with permission granted. The Web integration cases check that decision.
    permission = AsyncMock(return_value=True)
    monkeypatch.setattr(reflection, "legacy_writes_allowed", permission)
    events = []

    async def commit_event(self, **kwargs):
        events.append(SimpleNamespace(id="fixture", **kwargs))
        return events[-1]

    monkeypatch.setattr(turn.ActorSequencer, "commit_event", commit_event)
    coordinator = turn.TurnCoordinator(
        router=SimpleNamespace(), actor_id=ACTOR, persona_id="persona-test",
        cancels=turn.CancelRegistry(), settings=SimpleNamespace(data_dir=inputs.data_dir),
    )

    async def finish(turn_id, user_text, reply_text, recalled_keys=()):
        await coordinator._finalize(
            conversation=ConversationService(session, actor_id=ACTOR, persona_id="persona-test"),
            window_id=WINDOW, subject_id=SUBJECT, turn_id=turn_id,
            settlement=turn.TurnSettlement(turn.ReplyReceiptTarget(WINDOW, turn_id, 1, None), asyncio.Queue()),
            delivered=reply_text, target_label=None, stopped=False, error=None,
            user_text=user_text, recalled_keys=recalled_keys,
        )

    reply = "还记得那次航海展吗？我比较喜欢喝拿铁。"
    await finish("first", "说说近况吧", reply, first.memory_ids)
    permission.assert_awaited_once()
    assert "我比较喜欢喝拿铁" not in _prompt(await inputs.compile())
    assert events[-1].payload["recalled_keys"] == ["memory-test"]
    await post_turn(user_text="", reply_text=reply)
    assert "我比较喜欢喝拿铁" in _prompt(await inputs.compile())

    def read_previous(statement):
        col = statement.column_descriptions[0]
        if col["entity"] is turn.ActorEvent:
            return events[-1]
        if col["entity"] is turn.Message and col["name"] == "text":
            return reply
        return None

    session.scalar.side_effect = read_previous
    execute = session.execute
    session.execute = AsyncMock(return_value=[("memory-test", "上周参观了航海展", "航海展")])
    source = SimpleNamespace(text="别提这件事了", created_at=inputs.clock)
    keys = await _feedback(session, await session.get(Window, WINDOW), source, SUBJECT)
    assert keys == ("memory-test",)
    await post_turn(user_text=source.text, recalled_keys=keys)
    session.execute = execute
    session.scalar.side_effect = None
    session.scalar.return_value = None
    after = await inputs.compile()
    assert "我比较喜欢喝拿铁" in _prompt(after)
    assert after.memory_ids == [] and "上周参观了航海展" not in _prompt(after)


def test_repair_supports_wire_dicts_without_mutating_the_caller():
    history = [
        {"role": "assistant", "content": "查一下", "tool_calls": [{"id": "paired"}, {"id": "orphan"}]},
        {"role": "tool", "content": "旧工具结果", "tool_call_id": "paired", "name": "clock.now"},
    ]
    repaired = turn._repair_model_messages(history)
    assert repaired == [{**history[0], "tool_calls": [{"id": "paired"}]}, history[1]]
    assert history[0]["tool_calls"] == [{"id": "paired"}, {"id": "orphan"}]


class _Provider:
    kind = "openai_compatible"
    supports_native_tools = True

    def __init__(self):
        self.requests = []

    async def stream(self, request):
        self.requests.append(request)
        if request.tools and len(self.requests) == 1:
            yield ModelChunk(tool_call=ToolCall("fresh", CLOCK_NOW_TOOL_ID, "{}"), tool_call_complete=True)
            yield ModelChunk(done=True, finish_reason="tool_calls")
        else:
            yield ModelChunk(delta="这轮正文。")
            yield ModelChunk(done=True, finish_reason="stop")


@pytest.mark.parametrize("stopped_scope", [None, "other-window", WINDOW, "global"])
async def test_turn_repairs_tool_history_and_honors_emergency_stop(inputs, monkeypatch, stopped_scope):
    original = [
        ChatMessageIn("assistant", "查一下", tool_calls=(
            ToolCall("paired", CLOCK_NOW_TOOL_ID, "{}"),
            ToolCall("orphan", CLOCK_NOW_TOOL_ID, "{}"),
        )),
        ChatMessageIn("tool", "旧工具结果", provider_call_id="paired"),
        ChatMessageIn("tool", "无出处的工具结果", provider_call_id="stray"),
        ChatMessageIn("user", "给我看一下时间。"),
    ]
    compiled = await inputs.compile()
    compiled.messages = original
    monkeypatch.setattr(ContextCompiler, "compile", AsyncMock(return_value=compiled))

    @asynccontextmanager
    async def session_scope():
        yield inputs.session

    monkeypatch.setattr(turn, "session_scope", session_scope)
    monkeypatch.setattr(turn, "save_prompt_snapshot", AsyncMock())
    monkeypatch.setattr(turn.TurnCoordinator, "_finalize", AsyncMock())
    monkeypatch.setattr(ConversationService, "set_turn_state", AsyncMock())
    provider = _Provider()
    config = EffectiveConfig(
        revision=1,
        providers={"test": ProviderConfig(provider_id="test", kind="openai_compatible", enabled=True)},
        profiles={
            "dialogue.fast": ProfileBinding(profile="dialogue.fast", provider_id="test", model_id="test-model")
        },
    )
    stops = EmergencyStopRegistry()
    if stopped_scope is not None:
        stops.activate(stopped_scope)
    coordinator = turn.TurnCoordinator(
        router=ModelRouter(SimpleNamespace(provider_for=lambda config, binding: provider)),
        actor_id=ACTOR, persona_id="persona-test", cancels=turn.CancelRegistry(),
        settings=SimpleNamespace(data_dir=inputs.data_dir),
        tool_calls_enabled=True, tool_registry=build_default_registry(), emergency_stop_registry=stops,
    )
    queue = await coordinator.run_turn(
        window_id=WINDOW, subject_id=SUBJECT, turn_id="test-tool-turn", user_text="嗯", config=config,
    )
    events = []
    while (event := await asyncio.wait_for(queue.get(), timeout=3)) is not None:
        events.append(event)

    assert any(event.event == "delta" for event in events)
    first = provider.requests[0]
    assert [message.role for message in first.messages] == ["assistant", "tool", "user"]
    assert [call.provider_call_id for call in first.messages[0].tool_calls] == ["paired"]
    assert first.messages[1].provider_call_id == "paired"
    assert len(original[0].tool_calls) == 2
    if stopped_scope in {WINDOW, "global"}:
        assert len(provider.requests) == 1 and not first.tools
    else:
        assert CLOCK_NOW_TOOL_ID in {tool.name for tool in first.tools}
        assert len(provider.requests) == 2
        assistant, result = provider.requests[1].messages[-2:]
        assert assistant.tool_calls[0].provider_call_id == result.provider_call_id == "fresh"
        assert json.loads(result.content)["outcome"] == "succeeded"


@pytest.mark.parametrize(("reply", "feedback", "expected"), [
    ("你最近在忙什么？", "别提这个。", ()),
    ("你喜欢航海展吗？", "我不是说别提航海展了。", ()),
    ("你喜欢航海展吗？", "别提这个。", ("exhibit",)),
    ("航海展和胶片摄影怎么样？", "别提这个。", ()),
    ("航海展和胶片摄影怎么样？", "咱们先别提航海展了。", ("exhibit",)),
])
async def test_reaction_requires_a_specific_reference(reply, feedback, expected):
    session = SimpleNamespace(scalar=AsyncMock(return_value=reply), execute=AsyncMock(return_value=[
        ("exhibit", "上周参观了航海展", "航海展"),
        ("photo", "最近在练习胶片摄影", "胶片摄影"),
    ]))
    assert await living_hooks.mentioned_memories(
        session, subject_id=SUBJECT, window_id=WINDOW, turn_id="previous",
        recalled=("exhibit", "photo"), feedback=feedback,
    ) == expected
