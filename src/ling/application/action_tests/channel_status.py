"""Check the bound conversation before generation. Delivery rechecks at send time."""

from __future__ import annotations

from typing import Any

from sqlalchemy.ext.asyncio import AsyncSession

from ling.capabilities.channel_status import delivery_blocker
from ling.capabilities.channels import connector_for_instance
from ling.infra.models import ConnectorInstance, Window
from ling.ports.channel import ChannelConnector


async def preflight(
    app: Any,
    window: Window,
    db: AsyncSession,
) -> tuple[ChannelConnector | None, str | None]:
    if window.channel == "web":
        return None, None
    instance = window.trusted_instance_key
    if not instance or not window.platform_reference:
        return None, "所选会话缺少有效的平台绑定，请刷新后重新选择"
    directory = await db.get(ConnectorInstance, instance, populate_existing=True)
    if directory and directory.deleted_at is not None:
        return None, "会话绑定的连接已删除，请重新选择会话"
    if directory and not directory.enabled:
        return None, "会话绑定的连接已停用，请先在接入设置中启用"
    connector = connector_for_instance(app, *instance)
    if connector is None:
        runtime = getattr(app.state, "connector_runtime", None)
        if runtime and runtime.local_state(*instance) == "disabled":
            return None, "所选连接已停用，请先在接入设置中启用"
        if not directory and instance[1] != "default":
            return None, "没有找到会话绑定的连接，请核对接入设置"
        return None, "会话绑定的连接尚未加载，请核对接入配置和启动记录"
    if window.platform_account_ref:
        account = getattr(connector, "configured_account_id", None)
        if not account:
            return None, "当前实例尚未配置账号，无法核对会话绑定"
        if account != window.platform_account_ref:
            return None, "当前账号与所选会话绑定的账号不匹配，请切换到原账号"
    if reason := delivery_blocker(connector, proactive=True):
        return None, reason + "。本次未发送"
    return connector, None
