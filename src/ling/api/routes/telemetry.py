"""全链路轮次可观测性 API 路由。

挂载于 ``/v1`` 前缀下：
- ``GET /v1/telemetry/turns``：返回最近轮次的耗时/Token/Prompt Cache 汇总与明细（需登录）
"""

from __future__ import annotations

from typing import Any

from fastapi import APIRouter, Query

from ling.api.deps import CurrentAuth, SettingsDep
from ling.api.routes.logs import LOG_VIEWER_ROLES
from ling.ops.turn_telemetry import TURN_TELEMETRY_FILENAME, TurnTelemetryStore

router = APIRouter(tags=["telemetry"])


def _store(settings: SettingsDep) -> TurnTelemetryStore:
    return TurnTelemetryStore(settings.data_dir / TURN_TELEMETRY_FILENAME)


@router.get("/telemetry/turns")
async def get_turn_telemetry_route(
    auth: CurrentAuth,
    settings: SettingsDep,
    limit: int = Query(default=30, ge=1, le=200),
) -> dict[str, Any]:
    store = _store(settings)
    recent = store.list_recent(limit=limit)
    # 来信至回执的间隔可能暴露其他会话的延后处理情况，只供诊断角色查看。
    if auth.user.role not in LOG_VIEWER_ROLES:
        for row in recent:
            row.pop("reply_wait_ms", None)
    return {"summary": store.summarize(), "recent": recent}
