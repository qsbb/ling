"""Check a single outbound route, without sending a probe or changing its state."""

from __future__ import annotations

from dataclasses import dataclass

from ling.contracts.v1 import CapabilityDescriptor
from ling.ports.channel import ChannelConnector


@dataclass(frozen=True)
class Blocker:
    code: str
    message: str


_MISMATCH = Blocker("account_mismatch", "QQ 登录账号与绑定账号不符，请切换到原账号")
_WS_PROBLEMS = {
    "account_mismatch": _MISMATCH,
    "account_offline": Blocker("account_offline", "QQ 账号已离线，请在 NapCat 重新登录"),
    "login_failed": Blocker("login_failed", "QQ 登录账号核验失败，请检查 NapCat 的接口状态"),
    "connection_lost": Blocker("connection_lost", "QQ 连接已断开，请检查 NapCat 的连接状态"),
    "role_unsupported": Blocker("role_unsupported", "请将 NapCat 连接改为通用 WebSocket 接口"),
    "event_queue_full": Blocker("event_queue_full", "接收队列已满，请核对服务负载和连接状态"),
    "frame_too_large": Blocker("frame_too_large", "平台返回的数据过大，连接已暂停"),
}
_WS_PHASES = {
    "disabled": Blocker("instance_disabled", "所选 QQ 连接已停用"),
    "disconnected": _WS_PROBLEMS["connection_lost"],
    "awaiting_owner": Blocker("account_pending", "请先在接入设置中确认 QQ 登录账号"),
    "verifying": Blocker("connection_pending", "正在核对 QQ 登录账号，请稍后再试"),
    "listening": Blocker("connection_pending", "正在等待 NapCat 连入，请检查反向连接配置"),
    "dialing": Blocker("connection_pending", "正在连接 NapCat，请稍后再试"),
}


def delivery_problem(
    connector: ChannelConnector,
    *,
    is_group: bool = False,
    proactive: bool = False,
    caps: CapabilityDescriptor | None = None,
) -> Blocker | None:
    if getattr(connector, "_ling_runtime_active", True) is False:
        return Blocker("connection_changed", "所选连接已停止服务，请刷新连接设置")
    channel = connector.connector_id
    caps = caps or connector.capabilities()
    if channel == "onebot" and getattr(connector, "login_account_mismatch", False) is True:
        return _MISMATCH
    if not caps.enabled:
        if channel == "onebot":
            # HTTP 收包计数、另一个实例的连通性都不能证明当前 WebSocket 的状态。
            if getattr(connector, "single_ws", False):
                transport = getattr(connector, "ws_transport", None)
                read = getattr(transport, "status", None)
                state = read() if callable(read) else {}
                if state.get("identity") == "mismatch":
                    return _MISMATCH
                if reason := _WS_PROBLEMS.get(state.get("reason") or ""):
                    return reason
                if phase := _WS_PHASES.get(state.get("phase") or ""):
                    return phase
                return Blocker("connection_pending", "QQ 连接尚未就绪，请核对当前实例的连接状态")
            return Blocker("not_configured", "QQ 发送接口未配置，请检查 OneBot 的 HTTP 地址")
        if channel in {"qqbot", "qq", "wechat"}:
            name = "微信" if channel == "wechat" else "QQ 官方机器人"
            return Blocker("not_configured", f"{name}接入凭据尚未配置完整")
        return Blocker("instance_disabled", "当前渠道未启用，请核对实例状态")
    if is_group and not caps.supports_group:
        return Blocker("unsupported_capability", "当前渠道不支持群聊发送")
    if not is_group and not caps.supports_private:
        return Blocker("unsupported_capability", "当前渠道不支持私聊发送")
    if proactive and not caps.supports_proactive:
        if channel == "onebot":
            return Blocker("push_disabled", "所选 QQ 实例未开启主动推送")
        if channel in {"qq", "qqbot"}:
            return Blocker("push_disabled", "QQ 官方机器人未启用主动推送，请核对平台授权和实例设置")
        return Blocker("unsupported_capability", "当前渠道不支持主动推送")
    return None


def delivery_blocker(
    connector: ChannelConnector,
    *,
    is_group: bool = False,
    proactive: bool = False,
) -> str | None:
    blocked = delivery_problem(connector, is_group=is_group, proactive=proactive)
    return blocked.message if blocked else None
