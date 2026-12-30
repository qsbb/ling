"""视频执行期间的额外延迟（ASYNC-TOOL-DECISION §5）。

在独占环境运行 pytest -s tests/integration/benchmark_media_read.py。
真实 ASGI 和 PostgreSQL，固定模型输出。双方各预热一次，交替先后顺序，
每组 40 次。按最近秩分别求两组请求的 P95，再计算相对无任务基线的增量。
"""

from contextlib import nullcontext
from math import ceil

from sqlalchemy import delete

from ling.domains.media.jobs import outbox_event_id_for
from ling.infra.db import session_scope
from ling.infra.models import MediaReadJob, OutboxEvent
from tests.integration.conftest import TestEnv
from tests.integration.test_media_read_execution import (
    _fixed_reply,
    _grant_inbound,
    _held_video,
    _make_job,
    _more_evidence,
    _ordinary_turn,
    _register,
    _session_and_evidence,
)


async def _sample(env: TestEnv, busy: bool) -> tuple[float, float]:
    window, video, store = await _session_and_evidence(env)
    other = await _more_evidence(env, window)
    call_id = await _make_job(window, video) if busy else None
    async with _held_video(call_id, store) if call_id else nullcontext():
        # 登记也会产生新任务，必须放在对话后面。
        turn_ms = await _ordinary_turn(env, window)
        registered, register_ms = await _register(env, window, other)

    # 后续无任务样本不能继承任何排队作业。
    async with session_scope() as db:
        await db.execute(delete(OutboxEvent).where(OutboxEvent.id == outbox_event_id_for(registered)))
        await db.execute(delete(MediaReadJob).where(MediaReadJob.window_id == window))
    return turn_ms, register_ms


def _p95(values: list[float]) -> float:
    return sorted(values)[ceil(0.95 * len(values)) - 1]


async def test_extra_latency_with_held_video(logged_in: TestEnv) -> None:
    _fixed_reply(logged_in)
    await _grant_inbound(logged_in)
    await _sample(logged_in, False)
    await _sample(logged_in, True)

    pairs = []
    for i in range(40):
        order = (False, True) if i % 2 == 0 else (True, False)
        samples = {busy: await _sample(logged_in, busy) for busy in order}
        pairs.append((samples[False], samples[True]))

    extra = {}
    for index, name in enumerate(("普通对话", "登记")):
        idle = [a[index] for a, _ in pairs]
        busy = [b[index] for _, b in pairs]
        # 每次请求都用新窗口。交替采样可平衡先后顺序，但相邻请求并非同一个
        # 请求的两次执行，逐对相减会把无任务时也存在的抖动算成视频开销。
        baseline, held = _p95(idle), _p95(busy)
        extra[name] = held - baseline
        paired = _p95([b - a for a, b in zip(idle, busy, strict=True)])
        print(
            f"{name} 每组 {len(pairs)} 次 (ms) 无任务 P95={baseline:.2f}，挂起 P95={held:.2f}，"
            f"P95 增量={extra[name]:.2f}，相邻样本差值 P95（诊断）={paired:.2f}"
        )
    assert max(extra.values()) <= 200, extra
