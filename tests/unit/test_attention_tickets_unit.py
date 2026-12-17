"""私聊待看票据的纯函数部分：有空度判定、到期时刻、处境说明。"""

from __future__ import annotations

from datetime import UTC, datetime, timedelta

import pytest

from ling.domains.attention.availability import (
    FREE,
    GLANCE_DELAYS,
    MIN_GLANCE,
    SLEEP_RECHECK,
    Availability,
    glance_delay,
    read_availability,
)
from ling.domains.attention.tickets import MAX_BURST_COUNT, MAX_BURST_WAIT, _schedule
from ling.kernel.attention_tickets_runtime import attention_note_for

NOW = datetime(2026, 12, 1, 12, 0, tzinfo=UTC)


# ------------------------------------------------------------------ 有空度


@pytest.mark.parametrize(
    ("presence", "scene", "activity", "expired", "kind"),
    [
        ("available", "chat", None, False, "free"),
        ("low", "unknown", None, False, "free"),
        ("available", "focus", "act_1", False, "focus"),
        ("available", "errand", "act_1", False, "errand"),
        ("available", "rest", "act_1", False, "rest"),
        # 睡眠锚点 / 作息外：worker 只提交 rest、不挂活动
        ("available", "rest", None, False, "asleep"),
        ("resting", "chat", None, False, "resting"),
        # 场景过期 = 未知，不能拿旧场景当"她还在忙"
        ("available", "focus", "act_1", True, "free"),
        # 读不到精力也不猜她在忙
        (None, None, None, False, "free"),
    ],
)
def test_read_availability(presence, scene, activity, expired, kind) -> None:  # noqa: ANN001
    got = read_availability(
        presence_availability=presence,
        scene_state=scene,
        scene_activity_id=activity,
        scene_expired=expired,
    )
    assert got.kind == kind
    assert got.busy is (kind != "free")


def test_glance_delay_free_is_zero_and_asleep_is_recheck() -> None:
    assert glance_delay(FREE, pending_count=3, window_id="w") == timedelta(0)
    # 睡着时连发也不缩短（静音），只是定时复查醒没醒
    asleep = Availability("asleep")
    assert glance_delay(asleep, pending_count=1, window_id="w") == SLEEP_RECHECK
    assert glance_delay(asleep, pending_count=9, window_id="w") == SLEEP_RECHECK


def test_glance_delay_shrinks_with_repeated_messages_but_has_a_floor() -> None:
    focus = Availability("focus")
    delays = [glance_delay(focus, pending_count=n, window_id="win_x") for n in range(1, 8)]
    base = GLANCE_DELAYS["focus"]
    assert base * 0.8 <= delays[0] <= base * 1.2
    # 每多一条大致减半（抖动 ±20% 之内单调不增要求太强，只比较隔一条）
    assert delays[2] < delays[0]
    assert delays[4] < delays[2]
    assert min(delays) >= MIN_GLANCE
    assert delays[-1] == MIN_GLANCE


def test_glance_delay_is_reproducible_per_window() -> None:
    focus = Availability("focus")
    assert glance_delay(focus, pending_count=1, window_id="a") == glance_delay(
        focus, pending_count=1, window_id="a"
    )


# ------------------------------------------------------------------ 到期时刻


def _due(**kw):  # noqa: ANN003, ANN202
    base = {
        "now": NOW,
        "first_at": NOW,
        "count": 1,
        "channel": "onebot",
        "window_id": "win_a",
        "availability": FREE,
        "reply_when_available": True,
        "urgent": False,
        "previous_due": None,
        "previous_reason": None,
    }
    base.update(kw)
    return _schedule(**base)


def test_burst_quiet_matches_the_aggregator_debounce() -> None:
    """领域层不能 import kernel，两份取值靠这条断言保持一致。"""
    from ling.domains.attention.tickets import BURST_QUIET_MS
    from ling.kernel.bridge import _TICKET_CHANNELS
    from ling.kernel.inbound_aggregator import DEFAULT_DEBOUNCE_MS

    async_channels = {k: v for k, v in DEFAULT_DEBOUNCE_MS.items() if v > 0}
    assert async_channels == BURST_QUIET_MS
    assert set(BURST_QUIET_MS) == set(_TICKET_CHANNELS)


def test_burst_waits_for_quiet_after_the_latest_message() -> None:
    due, reason = _due()
    assert reason == "burst"
    assert due == NOW + timedelta(seconds=1)


def test_burst_never_waits_past_the_cap_from_the_first_message() -> None:
    first = NOW - timedelta(seconds=2.5)
    due, _ = _due(first_at=first, count=2)
    assert due == first + MAX_BURST_WAIT


def test_burst_stops_waiting_once_enough_messages_arrived() -> None:
    due, _ = _due(first_at=NOW - timedelta(seconds=1), count=MAX_BURST_COUNT)
    assert due == NOW


def test_busy_waits_for_a_glance_and_urgent_never_waits() -> None:
    focus = Availability("focus")
    due, reason = _due(availability=focus)
    assert reason == "busy"
    assert due - NOW >= GLANCE_DELAYS["focus"] * 0.8
    due, reason = _due(availability=focus, urgent=True)
    assert (due, reason) == (NOW, "urgent")
    # 一旦有一条紧急，后面再来的普通消息也不会把它推回去
    due, reason = _due(
        availability=focus, previous_due=NOW - timedelta(seconds=1), previous_reason="urgent"
    )
    assert reason == "urgent" and due == NOW - timedelta(seconds=1)


def test_busy_is_ignored_when_reply_when_available_is_off() -> None:
    due, reason = _due(availability=Availability("focus"), reply_when_available=False)
    assert reason == "burst"
    assert due == NOW + timedelta(seconds=1)


def test_more_messages_while_busy_bring_the_glance_earlier() -> None:
    focus = Availability("focus")
    first = NOW - timedelta(minutes=1)
    one, _ = _due(availability=focus, first_at=first, count=1)
    three, _ = _due(availability=focus, first_at=first, count=3)
    assert three < one


# ------------------------------------------------------------------ 处境说明


def test_note_for_a_glance_while_busy_states_facts_only() -> None:
    note = attention_note_for(
        availability=Availability("errand"),
        waited_kind="errand",
        first_at=NOW - timedelta(minutes=12),
        now=NOW,
        count=3,
    )
    assert "在外面办事" in note and "瞄了一眼" in note
    assert "这 3 条消息" in note and "12 分钟前" in note
    # 只陈述事实，不规定语气（ATTENTION-DESIGN §0）
    for word in ("应该", "道歉", "冷淡", "热情", "必须"):
        assert word not in note


def test_note_after_she_is_free_mentions_how_late_and_why() -> None:
    note = attention_note_for(
        availability=FREE,
        waited_kind="asleep",
        first_at=NOW - timedelta(minutes=95),
        now=NOW,
        count=1,
    )
    assert note.startswith("你刚有空看手机")
    assert "1 小时 35 分钟前" in note and "在睡觉" in note


def test_note_for_a_plain_burst() -> None:
    assert attention_note_for(
        availability=FREE, waited_kind=None, first_at=NOW, now=NOW, count=3
    ) == "对方连着发了 3 条，你一起看到了。"
    # 单条、没耽搁：不往提示词里塞废话
    assert attention_note_for(
        availability=FREE, waited_kind=None, first_at=NOW, now=NOW, count=1
    ) == ""


# ------------------------------------------------------------------ 回归测试


def _sample_envelope(*, reply_to: str | None = "plat_quote_99") -> dict:
    from ling.contracts.v1 import InputPart, InteractionEnvelope, Modality

    return InteractionEnvelope(
        connector_instance="onebot_main",
        external_event_id="evt_ticket_1",
        account_ref="100200300",
        window_ref="private:100200300",
        parts=[InputPart(modality=Modality.text, text="在吗")],
        reply_to=reply_to,
    ).model_dump(mode="json")


class _FakeScalarResult:
    def __init__(self, items: list[str]) -> None:
        self._items = items

    def all(self) -> list[str]:
        return list(self._items)


def _eval_visible_query(stmt, messages: list[dict]) -> list[str]:  # noqa: ANN001
    """按 SQLAlchemy WHERE 子句真实过滤假消息行，防止假绿。"""
    criteria = list(getattr(stmt, "_where_criteria", ()))
    compiled_parts = [str(c.compile(compile_kwargs={"literal_binds": True})) for c in criteria]
    required_state: str | None = None
    require_not_retracted = False
    has_visible_to_model = False
    for text in compiled_parts:
        if "messages.attention_state = 'unseen'" in text:
            required_state = "unseen"
        elif "messages.attention_state = 'seen'" in text:
            required_state = "seen"
        if text.strip() == "messages.retracted_at IS NULL":
            require_not_retracted = True
        if "messages.memory_hidden_at IS NULL" in text:
            has_visible_to_model = True

    matched: list[dict] = []
    for msg in messages:
        if msg.get("role", "user") != "user":
            continue
        if required_state is not None and msg.get("attention_state") != required_state:
            continue
        if require_not_retracted and msg.get("retracted_at") is not None:
            continue
        if has_visible_to_model:
            if msg.get("memory_hidden_at") is not None:
                continue
            if msg.get("retracted_at") is not None and not msg.get("retracted_after_seen"):
                continue
        matched.append(msg)
    matched.sort(key=lambda m: m["sequence"])
    return [m["id"] for m in matched]


@pytest.mark.asyncio
async def test_flush_retry_after_seen_commit_resumes_instead_of_cancelling(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """High #1: 首次尝试在标 seen 提交后失败，重试时不得以 no_visible_messages 作废。"""
    import contextlib
    from types import SimpleNamespace

    import ling.kernel.attention_tickets_runtime as runtime
    import ling.kernel.inbound_intake as intake
    from ling.domains.attention.tickets import ClaimedTicket

    row = SimpleNamespace(
        id="atk_retry_1",
        actor_id="actor_1",
        window_id="win_1",
        message_ids=["m1", "m2"],
        latest_message_id="m2",
        envelope=_sample_envelope(reply_to="plat_q1"),
        channel="onebot",
        trusted_instance=None,
        first_at=NOW - timedelta(seconds=10),
        due_at=NOW,
        wait_reason="burst",
        busy_kind=None,
        state="claimed",
        claim_generation=2,
        attempts=2,
    )
    messages = [
        {"id": "m1", "sequence": 1, "attention_state": "seen", "retracted_at": None, "retracted_after_seen": False, "memory_hidden_at": None},
        {"id": "m2", "sequence": 2, "attention_state": "seen", "retracted_at": None, "retracted_after_seen": False, "memory_hidden_at": None},
    ]

    class _FakeSession:
        async def get(self, model, pk, **_kw):  # noqa: ANN001, ANN003
            return row if pk == row.id else None

        async def scalars(self, stmt):  # noqa: ANN001
            return _FakeScalarResult(_eval_visible_query(stmt, messages))

    @contextlib.asynccontextmanager
    async def _fake_scope():
        yield _FakeSession()

    finished: list[tuple[str, str | None]] = []
    resumed_calls: list[tuple] = []

    async def _fake_finish(_session, _tid, _gen, *, state="done", error=None, now=None):  # noqa: ANN001
        finished.append((state, error))
        return True

    async def _fake_process(_app, _conn, _payload, *, trusted_instance_key=None, _ticket_resume=None):  # noqa: ANN001
        resumed_calls.append(_ticket_resume)
        return {"accepted": True, "retry": False}

    async def _fake_avail(_session, _actor_id, *, now=None):  # noqa: ANN001
        return FREE

    async def _fake_flags(_app, _window_id):  # noqa: ANN001
        return True, True, "global", "global"

    monkeypatch.setattr(runtime, "session_scope", _fake_scope)
    monkeypatch.setattr(runtime, "finish", _fake_finish)
    monkeypatch.setattr(runtime, "_current_availability", _fake_avail)
    monkeypatch.setattr(runtime, "_dialogue_flags", _fake_flags)
    monkeypatch.setattr(runtime, "_connector_for", lambda _app, _row: (object(), None))
    monkeypatch.setattr(intake, "process_inbound_payload", _fake_process)

    outcome = await runtime._flush(object(), ClaimedTicket(row.id, row.claim_generation), now=NOW)
    assert outcome == "done"
    assert len(resumed_calls) == 1
    env, latest_id, win_id, resume = resumed_calls[0]
    assert latest_id == "m2"
    assert win_id == "win_1"
    assert resume.message_ids == ("m1", "m2")
    assert env.reply_to == "plat_q1"
    assert finished == [("done", None)]


@pytest.mark.asyncio
async def test_flush_retry_still_cancels_when_all_seen_messages_were_recalled(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """High #1 反例：重试时若消息确实全部撤回（即便 retracted_after_seen=True），仍须作废。"""
    import contextlib
    from types import SimpleNamespace

    import ling.kernel.attention_tickets_runtime as runtime
    import ling.kernel.inbound_intake as intake
    from ling.domains.attention.tickets import ClaimedTicket

    row = SimpleNamespace(
        id="atk_recalled_1",
        actor_id="actor_1",
        window_id="win_1",
        message_ids=["m1", "m2"],
        latest_message_id="m2",
        envelope=_sample_envelope(),
        channel="onebot",
        trusted_instance=None,
        first_at=NOW - timedelta(seconds=10),
        due_at=NOW,
        wait_reason="burst",
        busy_kind=None,
        state="claimed",
        claim_generation=2,
        attempts=2,
    )
    messages = [
        {"id": "m1", "sequence": 1, "attention_state": "seen", "retracted_at": NOW, "retracted_after_seen": True, "memory_hidden_at": None},
        {"id": "m2", "sequence": 2, "attention_state": "seen", "retracted_at": NOW, "retracted_after_seen": True, "memory_hidden_at": None},
    ]

    class _FakeSession:
        async def get(self, model, pk, **_kw):  # noqa: ANN001, ANN003
            return row if pk == row.id else None

        async def scalars(self, stmt):  # noqa: ANN001
            return _FakeScalarResult(_eval_visible_query(stmt, messages))

    @contextlib.asynccontextmanager
    async def _fake_scope():
        yield _FakeSession()

    finished: list[tuple[str, str | None]] = []
    called = False

    async def _fake_finish(_session, _tid, _gen, *, state="done", error=None, now=None):  # noqa: ANN001
        finished.append((state, error))
        return True

    async def _fake_process(*_args, **_kwargs):  # noqa: ANN002, ANN003
        nonlocal called
        called = True
        return {"accepted": True}

    monkeypatch.setattr(runtime, "session_scope", _fake_scope)
    monkeypatch.setattr(runtime, "finish", _fake_finish)
    monkeypatch.setattr(intake, "process_inbound_payload", _fake_process)

    outcome = await runtime._flush(object(), ClaimedTicket(row.id, row.claim_generation), now=NOW)
    assert outcome == "cancelled"
    assert not called
    assert finished == [("cancelled", "no_visible_messages")]


@pytest.mark.asyncio
async def test_return_to_pending_preserves_urgent_flag_and_due_at_on_merge(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Medium #4: 重试中的 urgent 票据并入 busy 待看票据时，必须保留 urgent 与更早的 due_at。"""
    from types import SimpleNamespace

    import ling.domains.attention.tickets as tickets_mod

    urgent_due = NOW - timedelta(seconds=5)
    busy_due = NOW + timedelta(minutes=25)
    retry_backoff_due = NOW + timedelta(seconds=10)

    retrying = SimpleNamespace(
        id="atk_urgent",
        window_id="win_1",
        message_ids=["m1"],
        first_at=NOW - timedelta(seconds=20),
        due_at=urgent_due,
        wait_reason="urgent",
        state="claimed",
        lease_until=NOW + timedelta(minutes=5),
        last_error=None,
        updated_at=NOW,
    )
    other_busy = SimpleNamespace(
        id="atk_busy",
        window_id="win_1",
        message_ids=["m2"],
        first_at=NOW - timedelta(seconds=2),
        due_at=busy_due,
        wait_reason="busy",
        state="pending",
        updated_at=NOW,
    )

    class _FakeSession:
        flushed = False

        async def flush(self) -> None:
            self.flushed = True

    async def _noop_lock(_session, _window_id) -> None:  # noqa: ANN001
        return None

    async def _fake_pending(_session, _window_id, *, exclude=None):  # noqa: ANN001
        assert exclude == retrying.id
        return other_busy

    monkeypatch.setattr(tickets_mod, "_lock_window", _noop_lock)
    monkeypatch.setattr(tickets_mod, "_pending_for_window", _fake_pending)

    session = _FakeSession()
    await tickets_mod._return_to_pending(session, retrying, due_at=retry_backoff_due, now=NOW)

    assert session.flushed is True
    assert other_busy.wait_reason == "urgent"
    assert other_busy.due_at == urgent_due
    assert other_busy.message_ids == ["m1", "m2"]
    assert other_busy.first_at == retrying.first_at
    assert retrying.state == "cancelled"
    assert retrying.last_error == "merged_into:atk_busy"

    # 对照：普通 burst 票据并入 busy 票据时，不误升级为 urgent
    retrying_plain = SimpleNamespace(
        id="atk_plain",
        window_id="win_1",
        message_ids=["m3"],
        first_at=NOW - timedelta(seconds=3),
        due_at=NOW - timedelta(seconds=1),
        wait_reason="burst",
        state="claimed",
        lease_until=NOW + timedelta(minutes=5),
        last_error=None,
        updated_at=NOW,
    )
    other_busy_2 = SimpleNamespace(
        id="atk_busy_2",
        window_id="win_1",
        message_ids=["m4"],
        first_at=NOW,
        due_at=busy_due,
        wait_reason="busy",
        state="pending",
        updated_at=NOW,
    )

    async def _fake_pending_2(_session, _window_id, *, exclude=None):  # noqa: ANN001
        return other_busy_2

    monkeypatch.setattr(tickets_mod, "_pending_for_window", _fake_pending_2)
    await tickets_mod._return_to_pending(session, retrying_plain, due_at=retry_backoff_due, now=NOW)
    assert other_busy_2.wait_reason == "busy"
    assert other_busy_2.due_at == retry_backoff_due


@pytest.mark.asyncio
async def test_flush_clears_stale_reply_to_when_latest_message_recalled(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Low #7: 票据最后一条消息被撤回而回退到前一条时，清空信封上残留的 reply_to。"""
    import contextlib
    from types import SimpleNamespace

    import ling.kernel.attention_tickets_runtime as runtime
    import ling.kernel.inbound_intake as intake
    from ling.domains.attention.tickets import ClaimedTicket

    row = SimpleNamespace(
        id="atk_fallback_1",
        actor_id="actor_1",
        window_id="win_1",
        message_ids=["m1", "m2"],
        latest_message_id="m2",
        envelope=_sample_envelope(reply_to="plat_recalled_quote"),
        channel="onebot",
        trusted_instance=None,
        first_at=NOW - timedelta(seconds=5),
        due_at=NOW,
        wait_reason="burst",
        busy_kind=None,
        state="claimed",
        claim_generation=1,
        attempts=1,
    )
    messages = [
        {"id": "m1", "sequence": 1, "attention_state": "unseen", "retracted_at": None, "retracted_after_seen": False, "memory_hidden_at": None},
        {"id": "m2", "sequence": 2, "attention_state": "unseen", "retracted_at": NOW, "retracted_after_seen": False, "memory_hidden_at": None},
    ]

    class _FakeSession:
        async def get(self, model, pk, **_kw):  # noqa: ANN001, ANN003
            return row if pk == row.id else None

        async def scalars(self, stmt):  # noqa: ANN001
            return _FakeScalarResult(_eval_visible_query(stmt, messages))

    @contextlib.asynccontextmanager
    async def _fake_scope():
        yield _FakeSession()

    captured: list[tuple] = []

    async def _fake_finish(_session, _tid, _gen, **_kw):  # noqa: ANN001, ANN003
        return True

    async def _fake_process(_app, _conn, _payload, *, trusted_instance_key=None, _ticket_resume=None):  # noqa: ANN001
        captured.append(_ticket_resume)
        return {"accepted": True, "retry": False}

    async def _fake_avail(_session, _actor_id, *, now=None):  # noqa: ANN001
        return FREE

    async def _fake_flags(_app, _window_id):  # noqa: ANN001
        return True, True, "global", "global"

    monkeypatch.setattr(runtime, "session_scope", _fake_scope)
    monkeypatch.setattr(runtime, "finish", _fake_finish)
    monkeypatch.setattr(runtime, "_current_availability", _fake_avail)
    monkeypatch.setattr(runtime, "_dialogue_flags", _fake_flags)
    monkeypatch.setattr(runtime, "_connector_for", lambda _app, _row: (object(), None))
    monkeypatch.setattr(intake, "process_inbound_payload", _fake_process)

    outcome = await runtime._flush(object(), ClaimedTicket(row.id, row.claim_generation), now=NOW)
    assert outcome == "done"
    assert len(captured) == 1
    env, latest_id, _win_id, resume = captured[0]
    assert latest_id == "m1"
    assert resume.message_ids == ("m1",)
    assert env.reply_to is None
    # 原票据里存的字典未被原地污染
    assert row.envelope["reply_to"] == "plat_recalled_quote"
