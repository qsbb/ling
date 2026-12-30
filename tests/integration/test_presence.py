"""Presence 域：生活状态与当前场景。

三条硬规则，每条都有对应测试：
1. **状态只影响表达，不影响权利** —— 累不累都要回答用户
2. **过期状态不能当现状** —— 否则"我还在读书"会说三天
3. **结算幂等** —— 重放/双 worker 只按真正流逝的时间扣一次
"""

from __future__ import annotations

from datetime import UTC, datetime, timedelta

import pytest

from ling.domains.presence.service import (
    DEFAULT_SCENE_TTL,
    SCENE_STATES,
    PresenceService,
)
from ling.infra.db import session_scope
from tests.integration.conftest import TestEnv

pytestmark = pytest.mark.w0_web

ACTOR = "actor_ling"


def _svc(session):  # noqa: ANN001, ANN202
    return PresenceService(session, actor_id=ACTOR)


# ------------------------------------------------------------------ 精力与负担


async def test_defaults_are_available(logged_in: TestEnv) -> None:
    async with session_scope() as session:
        view = await _svc(session).view()
    assert view.availability == "available"
    assert view.describe() == "", "状态正常时不该往提示词里塞废话"


@pytest.mark.parametrize("offset", [timedelta(seconds=5), -timedelta(hours=8)])
async def test_first_settlement_starts_at_the_observation_and_never_rolls_back(
    logged_in: TestEnv, monkeypatch, offset,
) -> None:
    now = datetime(2031, 1, 5, 3, tzinfo=UTC)
    monkeypatch.setattr("ling.domains.presence.service.utcnow", lambda: now + offset)
    async with session_scope() as session:
        svc = _svc(session)
        row = await svc.settle(now=now)
        assert (row.settled_at, row.energy, row.social_load, row.satiety) == (now, 70, 20, 70)
        assert row.revision == 0
        newer = now + timedelta(hours=2)
        await svc.settle(now=newer)
        before = (row.energy, row.social_load, row.satiety, row.revision)
        assert row.energy < 70 and row.satiety < 70
        await svc.settle(now=now)
        assert row.settled_at == newer and (row.energy, row.social_load, row.satiety, row.revision) == before


async def test_energy_decays_with_elapsed_time(logged_in: TestEnv) -> None:
    now = datetime.now(UTC)
    async with session_scope() as session:
        svc = _svc(session)
        await svc.settle(now=now)
        before = (await svc.view(now=now)).energy
        after = (await svc.view(now=now + timedelta(hours=20))).energy
    assert after < before, "20 小时后精力没有下降"


async def test_settle_is_idempotent(logged_in: TestEnv) -> None:
    """同一时刻重复结算不能重复扣减。

    这是最容易写错的地方：如果每次读都扣一次，
    读三次提示词就会把精力扣光。
    """
    now = datetime.now(UTC)
    async with session_scope() as session:
        svc = _svc(session)
        await svc.settle(now=now)
    async with session_scope() as session:
        svc = _svc(session)
        first = (await svc.view(now=now + timedelta(hours=5))).energy
    async with session_scope() as session:
        svc = _svc(session)
        second = (await svc.view(now=now + timedelta(hours=5))).energy
    assert first == second, f"重复读取改变了精力: {first} → {second}"


async def test_replay_does_not_double_charge(logged_in: TestEnv) -> None:
    """重放同一时间点不重复扣减（双 worker 场景）。"""
    now = datetime.now(UTC)
    target = now + timedelta(hours=10)
    values = []
    for _ in range(3):
        async with session_scope() as session:
            values.append((await _svc(session).view(now=target)).energy)
    assert len(set(values)) == 1, f"重放导致精力漂移: {values}"


async def test_low_energy_describes_state_without_scripting_a_reply(logged_in: TestEnv) -> None:
    """精力变化有对应提示，不替角色决定如何说话。"""
    from sqlalchemy import update

    from ling.infra.models import PresenceState

    async with session_scope() as session:
        await _svc(session).settle()
    async with session_scope() as session:
        await session.execute(
            update(PresenceState).where(PresenceState.actor_id == ACTOR).values(energy=10)
        )
    async with session_scope() as session:
        view = await _svc(session).view()
    assert view.availability == "resting"
    text = view.describe()
    assert "精力较低" in text and "更短" not in text and "主动开口" not in text
    assert "不能" not in text and "拒绝" not in text


async def test_social_load_rises_per_turn(logged_in: TestEnv) -> None:
    now = datetime.now(UTC)
    async with session_scope() as session:
        svc = _svc(session)
        await svc.settle(now=now)
        before = (await svc.view(now=now)).social_load
    async with session_scope() as session:
        await _svc(session).on_turn(now=now)
    async with session_scope() as session:
        after = (await _svc(session).view(now=now)).social_load
    assert after > before


async def test_high_social_load_marks_low(logged_in: TestEnv) -> None:
    from sqlalchemy import update

    from ling.infra.models import PresenceState

    async with session_scope() as session:
        await _svc(session).settle()
    async with session_scope() as session:
        await session.execute(
            update(PresenceState)
            .where(PresenceState.actor_id == ACTOR)
            .values(energy=90, social_load=90)
        )
    async with session_scope() as session:
        view = await _svc(session).view()
    assert view.availability == "low"


# ------------------------------------------------------------------ 当前场景


def test_scene_states_include_unknown() -> None:
    """``unknown`` 是合法答案——没有证据就不硬编。"""
    assert "unknown" in SCENE_STATES


async def test_scene_unknown_by_default(logged_in: TestEnv) -> None:
    async with session_scope() as session:
        scene = await _svc(session).scene()
    assert scene.state == "unknown"
    assert scene.describe() == "", "unknown 不该产出提示词内容"


async def test_scene_commit_and_read(logged_in: TestEnv) -> None:
    async with session_scope() as session:
        await _svc(session).commit_scene(state="focus", activity_id="act_1")
    async with session_scope() as session:
        scene = await _svc(session).scene()
    assert scene.state == "focus"
    assert scene.activity_id == "act_1"
    assert "手头有事" in scene.describe()


async def test_scene_expires_to_unknown(logged_in: TestEnv) -> None:
    """过期后不能继续自述——这是"我还在读书说三天"的根因。"""
    now = datetime.now(UTC)
    async with session_scope() as session:
        await _svc(session).commit_scene(state="focus", now=now)
    async with session_scope() as session:
        scene = await _svc(session).scene(now=now + DEFAULT_SCENE_TTL + timedelta(seconds=1))
    assert scene.state == "unknown"
    assert scene.expired is True
    assert scene.describe() == ""


@pytest.mark.parametrize(("origin", "activity_id"), [
    ("user_stated", None), ("tool_receipt", None), ("simulated", "act_rest"),
])
async def test_scene_within_ttl_is_visible(
    logged_in: TestEnv, origin: str, activity_id: str | None,
) -> None:
    now = datetime.now(UTC)
    async with session_scope() as session:
        await _svc(session).commit_scene(state="rest", origin=origin, activity_id=activity_id, now=now)
    async with session_scope() as session:
        scene = await _svc(session).scene(now=now + timedelta(minutes=5))
    assert scene.state == "rest"
    assert "歇着" in scene.describe()


async def test_simulated_rest_alone_cannot_establish_body_state(logged_in: TestEnv) -> None:
    now = datetime.now(UTC)
    async with session_scope() as session:
        await _svc(session).commit_scene(state="rest", now=now)
        scene = await _svc(session).scene(now=now)
        assert scene.expired and scene.state == "unknown" and not scene.describe()


async def test_simulated_scene_is_labelled(logged_in: TestEnv) -> None:
    """模拟生活必须明示，不能冒充真实经历。"""
    async with session_scope() as session:
        await _svc(session).commit_scene(state="focus", origin="simulated")
    async with session_scope() as session:
        scene = await _svc(session).scene()
    assert "模拟" in scene.describe()


async def test_tool_receipt_scene_not_labelled_simulated(logged_in: TestEnv) -> None:
    async with session_scope() as session:
        await _svc(session).commit_scene(state="errand", origin="tool_receipt")
    async with session_scope() as session:
        scene = await _svc(session).scene()
    assert "模拟" not in scene.describe()


async def test_clear_scene_resets_to_unknown(logged_in: TestEnv) -> None:
    async with session_scope() as session:
        await _svc(session).commit_scene(state="focus")
    async with session_scope() as session:
        await _svc(session).clear_scene()
    async with session_scope() as session:
        scene = await _svc(session).scene()
    assert scene.state == "unknown"


async def test_unknown_scene_state_rejected(logged_in: TestEnv) -> None:
    async with session_scope() as session:
        with pytest.raises(ValueError):
            await _svc(session).commit_scene(state="做梦")


async def _force_energy(energy: int) -> None:
    from sqlalchemy import update

    from ling.infra.models import PresenceState

    async with session_scope() as session:
        await _svc(session).settle()
    async with session_scope() as session:
        await session.execute(
            update(PresenceState).where(PresenceState.actor_id == ACTOR).values(energy=energy)
        )


async def test_resting_energy_recovers(logged_in: TestEnv) -> None:
    """累到该歇了的时候，精力必须**回升**。

    只减不增的话，跑够小时数就永远 resting，于是永久不接话——外面看到的是
    "她突然不理我了"，日志里只有一条正常的 `skip_code=resting`。
    """
    await _force_energy(10)
    now = datetime.now(UTC)
    async with session_scope() as session:
        svc = _svc(session)
        low = await svc.view(now=now)
        later = await svc.view(now=now + timedelta(hours=5))
    assert low.availability == "resting"
    assert later.energy > low.energy, f"歇了 5 小时精力没回升：{low.energy} → {later.energy}"


async def test_energy_never_sticks_at_the_floor(logged_in: TestEnv) -> None:
    """跑很久之后仍然能聊——不允许永久卡在 resting。

    这条是上面那个 bug 的回归位：把恢复速率改成 0，它会红。
    """
    await _force_energy(10)
    now = datetime.now(UTC)
    async with session_scope() as session:
        svc = _svc(session)
        # 每 6 小时看一次，模拟"她过日子"式的时间推进，共 3 天
        views = [await svc.view(now=now + timedelta(hours=6 * i)) for i in range(1, 13)]
    assert any(v.availability != "resting" for v in views), "三天里一次都没恢复到可以说话"


async def test_never_committed_scene_is_not_logged_as_upstream_fallback(
    logged_in: TestEnv, monkeypatch: pytest.MonkeyPatch
) -> None:  # noqa: F811
    """「从没提交过场景」是**正常默认状态**，不许记成 `upstream_fallback`。

    这是一条真实的日志噪声修复。`scene()` 在库里没有 `scene_commits` 行时返回
    `state=unknown, expired=False`——这是新装、长期没跑场景投影、刚清理过的
    **最常见**状态。原来 `resolve_scene` 无条件调 `log_fallback`，于是每一次
    首屏读仪表盘、每一次看手机都往行为日志里塞一条 `upstream_fallback`。
    行为日志是 500 条环形缓冲，很快被"一切正常"刷满，真正的回退反而看不见。

    与 `domains/fallback.py` 开头的取向一致：**上游为空是正常状态，不是故障**。
    只有故障类（failed/unavailable）才值得记一条。
    """
    from ling.domains import fallback as fallback_module

    calls: list[str] = []
    real = fallback_module.log_fallback

    def spy(resolved, *, consumer: str):  # noqa: ANN001, ANN202
        calls.append(consumer)
        return real(resolved, consumer=consumer)

    monkeypatch.setattr(fallback_module, "log_fallback", spy)

    async with session_scope() as session:
        svc = _svc(session)
        view = await svc.scene()
        # 前提：库里确实没有场景行（否则本用例测的不是这条路径）
        assert view.state == "unknown"
        assert view.expired is False
        _value, resolved = svc.resolve_scene(view)

    # 结论 1：确实回退了（值是领域默认，不是编造的场景）
    assert resolved.used_default is True
    assert resolved.value.state == "unknown"
    # 结论 2：但**没有**记一条行为日志
    assert calls == [], (
        f"「从没提交过场景」被记成了 upstream_fallback（{calls}）——"
        "500 条环形日志会被这种正常状态刷满"
    )


@pytest.mark.parametrize("hours,energy", [(8, 70), (48, 26), (123, 18)])
async def test_frequency_independent_settlement(logged_in: TestEnv, hours: int, energy: int) -> None:
    from ling.infra.models import PresenceState

    start = datetime(2026, 1, 1, tzinfo=UTC)
    end = start + timedelta(hours=hours)
    results = []
    for steps in (1, 8, 32):
        actor = f"clock-{steps}"
        async with session_scope() as session:
            session.add(PresenceState(actor_id=actor, energy=energy, settled_at=start))
        async with session_scope() as session:
            svc = PresenceService(session, actor_id=actor)
            for i in range(1, steps + 1):
                when = start + (end - start) * i / steps
                projected = await svc.snapshot(now=when)
                settled = await svc.view(now=when)
                assert projected == settled
        async with session_scope() as session:
            results.append(await PresenceService(session, actor_id=actor).snapshot(now=end))
    assert results[0] == results[1] == results[2]
    if hours == 8:
        assert (results[0].energy, results[0].satiety) == (58, 30)

@pytest.mark.parametrize("minutes", [6, 18, 30, 42, 54])
async def test_half_unit_does_not_depend_on_polling(logged_in, minutes):
    from ling.infra.models import PresenceState

    start = datetime(2026, 1, 1, tzinfo=UTC)
    measurements = []
    for step in (minutes, 1):
        async with session_scope() as db:
            actor = f"at-{step}-minutes"
            db.add(PresenceState(actor_id=actor, energy=70, satiety=70, settled_at=start))
            await db.flush()
            presence = PresenceService(db, actor_id=actor)
            for t in range(step, minutes + 1, step):
                row = await presence.settle(now=start + timedelta(minutes=t))
            measurements.append((row.energy,row.satiety,row.body["balance"],row.body["water"]))
    assert measurements[0][1] == round(70-5*minutes/60)
    assert measurements[0] == measurements[1]
