"""表情包外发：她选、代码只守边界（渠道 / 库存 / 频率冷却），并且真的接进了运行链路。

判据（先于实现写定）：

1. 宣告：只在**投递层真的接了**的渠道（OneBot）宣告；Web/qqbot 即使矩阵或库存
   允许也不宣告。只列有可发送图片的情绪；「从不」不宣告；冷却内不宣告，过了冷却恢复；
2. 解析：所有标记一律剥掉；只认**最后一个**本轮宣告过的情绪；中文名可用；
   只含已宣告情绪的标记时也保留选择；
3. 选图：data URL 转成 OneBot 认的 ``base64://``；冷却内二次核对拒绝；
4. 投递（`InboundBridge._deliver_sticker`，用假会话/假投递服务直接调）：
   发出的是**无正文、只带图片**的一条，送达后记冷却；没宣告的情绪不调用投递；
5. 接线（AST 和投递行为）：编译期把宣告写进 ``compiled_meta["sticker_offer"]``；
   收尾按 ``expression_env.sticker_emotions`` 解析并把 ``sticker`` 写进 expression；
   bridge 只在正文全部送达且无未知结果时补发表情包。
"""

from __future__ import annotations

import ast
import json
from datetime import UTC, datetime, timedelta
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from ling.capabilities.sticker_choice import (
    STICKER_SENDS_FILENAME,
    parse_sticker_choice,
    pick_sticker_ref,
    record_sticker_sent,
    render_sticker_help,
    sticker_offer,
)
from ling.domains.media.stickers import StickerStore

ROOT = Path(__file__).resolve().parents[2] / "src" / "ling"
PNG_URL = "data:image/png;base64,iVBORw0KGgo="
NOW = datetime(2026, 11, 30, 12, 0, tzinfo=UTC)


def _store(tmp_path: Path, *, frequency: str = "occasional") -> StickerStore:
    store = StickerStore(tmp_path / "stickers.json")
    store.add_sticker(label="笑", emotion="happy", image_url=PNG_URL, mime_type="image/png")
    store.add_sticker(
        label="外链", emotion="shy", image_url="https://img.example.test/shy.gif", mime_type="image/gif"
    )
    store.add_unlabeled_sticker(label="待分类", image_url=PNG_URL, mime_type="image/png")
    store.set_frequency(frequency)
    return store


# ---------------------------------------------------------------- 宣告


def test_offer_only_on_channels_whose_delivery_is_wired(tmp_path: Path) -> None:
    _store(tmp_path)
    assert sticker_offer(tmp_path, channel="onebot", window_id="w1", now=NOW) == ("happy", "shy")
    for channel in ("web", "qqbot", "bilibili", ""):
        assert sticker_offer(tmp_path, channel=channel, window_id="w1", now=NOW) == ()


def test_offer_lists_only_labeled_sendable_stickers(tmp_path: Path) -> None:
    store = StickerStore(tmp_path / "stickers.json")
    store.add_unlabeled_sticker(label="待分类", image_url=PNG_URL, mime_type="image/png")
    assert sticker_offer(tmp_path, channel="onebot", window_id="w1", now=NOW) == ()


def test_never_frequency_offers_nothing(tmp_path: Path) -> None:
    _store(tmp_path, frequency="never")
    assert sticker_offer(tmp_path, channel="onebot", window_id="w1", now=NOW) == ()


@pytest.mark.parametrize(("frequency", "cooldown"), [("occasional", 30), ("active", 5)])
def test_cooldown_hides_and_then_restores_the_offer(
    tmp_path: Path, frequency: str, cooldown: int
) -> None:
    _store(tmp_path, frequency=frequency)
    record_sticker_sent(tmp_path, "w1", now=NOW)

    inside = NOW + timedelta(minutes=cooldown - 1)
    after = NOW + timedelta(minutes=cooldown + 1)
    assert sticker_offer(tmp_path, channel="onebot", window_id="w1", now=inside) == ()
    assert sticker_offer(tmp_path, channel="onebot", window_id="w1", now=after) == ("happy", "shy")
    # 冷却按窗口：别的窗口不受影响。
    assert sticker_offer(tmp_path, channel="onebot", window_id="w2", now=inside) == ("happy", "shy")


def test_help_is_empty_without_emotions_and_lists_only_offered_ones() -> None:
    assert render_sticker_help(()) == ""
    text = render_sticker_help(("happy",))
    assert "[sticker:情绪]" in text
    assert "happy（开心）" in text
    assert "shy" not in text


# ---------------------------------------------------------------- 解析


def test_parse_strips_every_marker_and_keeps_the_last_offered_choice() -> None:
    cleaned, choice = parse_sticker_choice(
        "今天好开心[sticker:shy] 去吃火锅吧[sticker:happy]", allowed={"happy"}
    )
    assert cleaned == "今天好开心 去吃火锅吧"
    assert choice == "happy"


def test_parse_keeps_the_last_choice_when_several_are_offered() -> None:
    """区分"取第一个"与"取最后一个"：两个都宣告过时，只有取最后一个才是 happy。"""
    _, choice = parse_sticker_choice("嘿[sticker:shy]嘿[sticker:happy]", allowed={"shy", "happy"})
    assert choice == "happy"


def test_parse_rejects_unoffered_emotions_but_still_strips_them() -> None:
    cleaned, choice = parse_sticker_choice("好呀[sticker:cheer]", allowed={"happy"})
    assert cleaned == "好呀"
    assert choice is None


def test_parse_accepts_chinese_label() -> None:
    assert parse_sticker_choice("晚安[sticker:晚安]", allowed={"goodnight"}) == ("晚安", "goodnight")


def test_marker_only_reply_keeps_the_sticker_choice() -> None:
    assert parse_sticker_choice("[sticker:happy]", allowed={"happy"}) == ("", "happy")


def test_parse_without_any_offer_strips_and_chooses_nothing() -> None:
    assert parse_sticker_choice("嗯嗯[sticker:happy]", allowed=()) == ("嗯嗯", None)


# ---------------------------------------------------------------- 选图


def test_pick_converts_data_url_to_onebot_base64(tmp_path: Path) -> None:
    _store(tmp_path)
    picked = pick_sticker_ref(tmp_path, channel="onebot", window_id="w1", emotion="happy", now=NOW)
    assert picked is not None
    assert picked[1] == "base64://iVBORw0KGgo="
    shy = pick_sticker_ref(tmp_path, channel="onebot", window_id="w1", emotion="shy", now=NOW)
    assert shy is not None and shy[1] == "https://img.example.test/shy.gif"


def test_pick_rechecks_cooldown_before_sending(tmp_path: Path) -> None:
    _store(tmp_path)
    record_sticker_sent(tmp_path, "w1", now=NOW)
    later = NOW + timedelta(minutes=1)
    assert pick_sticker_ref(tmp_path, channel="onebot", window_id="w1", emotion="happy", now=later) is None


# ---------------------------------------------------------------- 投递（bridge 方法）


class _Gate:
    def __init__(self) -> None:
        self.lock = self

    async def __aenter__(self):  # noqa: ANN204
        return self

    async def __aexit__(self, *exc: object) -> None:
        return None

    async def pace(self, *, first: bool) -> None:  # noqa: ARG002
        return None


class _Service:
    def __init__(self) -> None:
        self.messages: list[object] = []

    async def deliver(self, *, connector, message, **kwargs):  # noqa: ANN001, ANN003, ANN201, ARG002
        self.messages.append(message)
        return SimpleNamespace(delivered=True, skipped=False, state=None, detail="")


def _bridge(tmp_path: Path):  # noqa: ANN202
    from ling.kernel.bridge import InboundBridge

    async def get(model, key, **kwargs):  # noqa: ANN001, ANN003, ANN202, ARG001
        return SimpleNamespace(window_id="w1")

    async def commit() -> None:
        return None

    bridge = InboundBridge.__new__(InboundBridge)
    bridge.direct_inbound_debug = False
    bridge._group_arrival = None
    bridge._session = SimpleNamespace(get=get, commit=commit)
    bridge._connector = SimpleNamespace(connector_id="onebot")
    bridge._settings = SimpleNamespace(data_dir=tmp_path)
    bridge._actor_id = "actor_ling"
    return bridge


async def _allowed() -> bool:
    return True


async def _send(bridge, service: _Service, emotion: str) -> bool:  # noqa: ANN001
    return (await bridge._deliver_sticker(
        envelope=SimpleNamespace(window_ref="inst:private:100200300"),
        emotion=emotion,
        turn_id="turn-1",
        subject_id="subject_1",
        is_group=False,
        service=service,
        gate=_Gate(),
        plan_id="plan_turn-1",
        part_ordinal=2,
        delivery_allowed=_allowed,
    )).delivered


@pytest.mark.asyncio
async def test_bridge_sends_an_image_only_message_and_starts_cooldown(tmp_path: Path) -> None:
    _store(tmp_path)
    service = _Service()

    assert await _send(_bridge(tmp_path), service, "happy") is True

    (message,) = service.messages
    assert message.text == ""
    assert message.media_refs == ["base64://iVBORw0KGgo="]
    sends = json.loads((tmp_path / STICKER_SENDS_FILENAME).read_text(encoding="utf-8"))
    assert "w1" in sends["windows"]


@pytest.mark.asyncio
async def test_bridge_does_not_send_an_unoffered_emotion(tmp_path: Path) -> None:
    _store(tmp_path)
    service = _Service()
    assert await _send(_bridge(tmp_path), service, "cheer") is False
    assert service.messages == []
    assert not (tmp_path / STICKER_SENDS_FILENAME).exists()


# ---------------------------------------------------------------- 接线（AST）


def _calls(tree: ast.AST, name: str) -> list[ast.Call]:
    out = []
    for node in ast.walk(tree):
        if isinstance(node, ast.Call):
            func = node.func
            called = func.attr if isinstance(func, ast.Attribute) else getattr(func, "id", None)
            if called == name:
                out.append(node)
    return out


def test_context_offers_and_snapshots_the_sticker_emotions() -> None:
    tree = ast.parse((ROOT / "kernel" / "context.py").read_text(encoding="utf-8"))
    assert _calls(tree, "sticker_offer"), "编译期没有计算表情包宣告"
    assert _calls(tree, "render_sticker_help"), "编译期没有把表情包说明交给她"
    snapshot = [
        node
        for node in ast.walk(tree)
        if isinstance(node, ast.Subscript)
        and isinstance(node.value, ast.Name)
        and node.value.id == "compiled_meta"
        and isinstance(node.slice, ast.Constant)
        and node.slice.value == "sticker_offer"
        and isinstance(node.ctx, ast.Store)
    ]
    assert snapshot, "宣告没有写进 compiled_meta，收尾无法按同一份快照判定"


def test_turn_parses_against_the_snapshot_and_reports_the_choice() -> None:
    source = (ROOT / "kernel" / "turn.py").read_text(encoding="utf-8")
    tree = ast.parse(source)
    (parse_call,) = _calls(tree, "parse_sticker_choice")
    allowed = next(kw.value for kw in parse_call.keywords if kw.arg == "allowed")
    assert "sticker_emotions" in ast.unparse(allowed)
    envs = [
        call for call in _calls(tree, "TurnEnvironment")
        if any(kw.arg == "sticker_emotions" for kw in call.keywords)
    ]
    assert envs, "TurnEnvironment 没有带上编译期的表情包宣告"
    payload_keys = {
        key.value
        for node in ast.walk(tree)
        if isinstance(node, ast.Dict)
        for key in node.keys
        if isinstance(key, ast.Constant)
    }
    assert "sticker" in payload_keys


def test_turn_reads_only_a_list_snapshot_of_offered_emotions() -> None:
    """必须失败于：把 ``meta`` 里任意可迭代值都当情绪表。

    字符串也可迭代：``"happy"`` 会被拆成 h/a/p/y 四个"已宣告情绪"。
    """
    from ling.kernel.turn import _offered_sticker_emotions

    offered = SimpleNamespace(meta={"sticker_offer": ["happy", "shy"]})
    assert _offered_sticker_emotions(offered) == frozenset({"happy", "shy"})
    assert _offered_sticker_emotions(SimpleNamespace(meta={"sticker_offer": "happy"})) == frozenset()
    assert _offered_sticker_emotions(SimpleNamespace(meta={})) == frozenset()
    assert _offered_sticker_emotions(SimpleNamespace()) == frozenset()


@pytest.mark.asyncio
@pytest.mark.parametrize(("budget", "expected"), [(1, ["甲乙丙"]), (2, ["甲乙丙", "丁戊己"])])
async def test_bridge_sends_sticker_only_after_all_text_parts_landed(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, budget: int, expected: list[str],
) -> None:
    """同一条群消息受渠道硬上限拆成两段。第一段成功不能证明整条正文送达。"""
    from ling.capabilities.delivery import DeliveryService
    from ling.contracts.v1 import OperationState
    from ling.kernel import bridge as module

    bridge = _bridge(tmp_path)
    bridge._connector.capabilities = lambda: SimpleNamespace(max_text_length=3)
    bridge._runtime_snapshot = bridge._trusted_instance_key = None
    bridge._session.scalar = AsyncMock(return_value=None)
    bridge._session.get = AsyncMock(return_value=None)
    bridge._group_sender_allowed = AsyncMock(return_value=True)
    bridge._deliver_sticker = AsyncMock()
    gate = _Gate()
    gate.pace = AsyncMock()
    monkeypatch.setattr(module, "_gate_for", lambda _: gate)
    monkeypatch.setattr(DeliveryService, "original_group_plan", AsyncMock(return_value=(False, None)))
    send = AsyncMock(return_value=SimpleNamespace(
        delivered=True, skipped=False, state=OperationState.succeeded, detail="",
        operation_id="op_test", receipt=None,
    ))
    monkeypatch.setattr(DeliveryService, "deliver", send)
    request = dict(
        envelope=SimpleNamespace(window_ref="inst:group:100200300"), text="甲乙丙丁戊己",
        turn_id="turn-1", subject_id="subject-1", expression={"sticker": "happy"},
        group_max_parts=budget,
    )
    result = await bridge._deliver(**request)
    assert [call.kwargs["message"].text for call in send.await_args_list] == expected
    assert (result.parts_sent, result.parts_total) == (len(expected), 2)
    if budget == 1:
        bridge._deliver_sticker.assert_not_awaited()
        return
    bridge._deliver_sticker.assert_awaited_once()
    assert bridge._deliver_sticker.await_args.kwargs["part_ordinal"] == 3

    # Even with matching counts, an uncertain outcome must suppress the sticker.
    bridge._deliver_sticker.reset_mock()
    monkeypatch.setattr(module, "deliver_text", AsyncMock(return_value=module.ReplyDelivery(2, 2, uncertain=True)))
    await bridge._deliver(**request)
    bridge._deliver_sticker.assert_not_awaited()


class _LockedGate:
    """真锁的窗口发送闸：``pace`` 里让出一次事件循环，给并发的另一轮插队的机会。"""

    def __init__(self) -> None:
        import asyncio

        self.lock = asyncio.Lock()
        self._sleep = asyncio.sleep

    async def pace(self, *, first: bool) -> None:  # noqa: ARG002
        await self._sleep(0)


@pytest.mark.asyncio
async def test_concurrent_turns_in_one_window_send_at_most_one_sticker(tmp_path: Path) -> None:
    """必须失败于：冷却判定在窗口发送锁之外。

    同一窗口两轮并发补发表情包：锁外判定时两轮都看到"不在冷却"，再先后拿锁
    各发一张，冷却形同虚设。判定、发送、记账在同一把锁里时，第二轮拿到锁时
    已经看得到第一轮记下的冷却。
    """
    import asyncio

    _store(tmp_path)
    service = _Service()
    bridge = _bridge(tmp_path)
    gate = _LockedGate()

    async def send(turn_id: str) -> bool:
        return (await bridge._deliver_sticker(
            envelope=SimpleNamespace(window_ref="inst:group:100200300"),
            emotion="happy",
            turn_id=turn_id,
            subject_id="subject_1",
            is_group=True,
            service=service,
            gate=gate,
            plan_id=None,
            part_ordinal=None,
            delivery_allowed=_allowed,
        )).delivered

    results = await asyncio.gather(send("turn-a"), send("turn-b"))

    assert sorted(results) == [False, True]
    assert len(service.messages) == 1
