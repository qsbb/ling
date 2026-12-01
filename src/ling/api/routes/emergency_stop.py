"""所有者管理对话工具急停的入口。"""

from datetime import datetime
from typing import Annotated

from fastapi import APIRouter, Depends, Query
from pydantic import BaseModel, ConfigDict, Field

from ling.api.deps import SettingsDep
from ling.api.errors import LingError
from ling.api.guards import OwnerAuth, OwnerWrite, OwnerWriteAction
from ling.contracts.v1 import ErrorCode
from ling.kernel.tool_view import EMERGENCY_STOP_FILENAME, EmergencyStopRegistry

router = APIRouter(prefix="/tools/emergency-stop", tags=["tools"])

# 窗口使用 win_ 前缀，AstrBot 导入窗口使用 win_as_ 前缀。
_SCOPE_PATTERN = r"^(global|win_(as_)?[0-9a-f]{24})$"


class EmergencyStopRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    scope: str = Field(pattern=_SCOPE_PATTERN)


class EmergencyStopStatus(BaseModel):
    global_active: bool
    global_activated_at: datetime | None = None
    windows: dict[str, datetime]
    state_unavailable: bool = False


def _registry(settings: SettingsDep) -> EmergencyStopRegistry:
    return EmergencyStopRegistry(settings.data_dir / EMERGENCY_STOP_FILENAME)


RegistryDep = Annotated[EmergencyStopRegistry, Depends(_registry)]


@router.get("")
def get_emergency_stop(auth: OwnerAuth, registry: RegistryDep) -> EmergencyStopStatus:
    return _status(registry)


@router.put("")
def activate_emergency_stop(
    body: EmergencyStopRequest, auth: OwnerWrite, registry: RegistryDep,
) -> EmergencyStopStatus:
    return _update(registry, body.scope, activate=True)


@router.delete("")
def clear_emergency_stop(
    scope: Annotated[str, Query(pattern=_SCOPE_PATTERN)],
    auth: OwnerWriteAction,
    registry: RegistryDep,
) -> EmergencyStopStatus:
    return _update(registry, scope, activate=False)


def _update(registry: EmergencyStopRegistry, scope: str, *, activate: bool) -> EmergencyStopStatus:
    try:
        if activate:
            registry.activate(scope)
        else:
            registry.clear(scope)
    except (OSError, ValueError) as exc:
        # 需要先恢复可读取的状态文件，避免覆盖仍可能有效的窗口急停。
        raise LingError(
            ErrorCode.internal,
            "无法更新工具急停状态",
            status_code=503,
            detail="emergency_stop_state_unavailable",
        ) from exc
    return _status(registry)


def _status(registry: EmergencyStopRegistry) -> EmergencyStopStatus:
    scopes = registry.snapshot()
    if scopes is None:
        return EmergencyStopStatus(global_active=True, windows={}, state_unavailable=True)
    global_activated_at = scopes.pop("global", None)
    return EmergencyStopStatus(
        global_active=global_activated_at is not None,
        global_activated_at=global_activated_at,
        windows=scopes,
    )
