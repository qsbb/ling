"""渠道构造：连接器与配置的**单一来源**。

为什么单独抽出来：API 路由与 worker 都要构造连接器。
两处各写一遍环境变量解析，迟早会漂（一边读了新变量、另一边没读），
表现为"网页里能收到消息，主动提醒却发不出去"这类难查的问题。

现在有两条 QQ 接入路径：

- ``onebot``：NapCat 等 OneBot 实现，直接按 QQ 号发
- ``qqbot``：QQ 官方机器人（开放平台），openid 身份 + ``msg_id`` 被动回复

两者的配置项、能力声明与"能不能主动推送"的判定完全不同，但都必须经过
这里，不能让调用方自己去读环境变量。
"""

from __future__ import annotations

import os
from typing import TYPE_CHECKING, Any

from ling.capabilities.channel_status import delivery_blocker

if TYPE_CHECKING:  # pragma: no cover
    from ling.ports.channel import ChannelConnector


def onebot_config():  # noqa: ANN201
    """从环境变量读 OneBot 配置。"""
    from connectors.onebot.settings import DEFAULT_MEDIA_HOSTS, OneBotConfig

    # 媒体域名白名单：逗号分隔可覆盖默认值。默认是 QQ/微信图床。
    raw_hosts = os.environ.get("LING_ONEBOT_MEDIA_HOSTS") or ""
    hosts = frozenset(
        part.strip().lower() for part in raw_hosts.split(",") if part.strip()
    )
    return OneBotConfig(
        transport=os.environ.get("LING_ONEBOT_TRANSPORT") or "legacy",
        ws_listener=os.environ.get("LING_ONEBOT_WS_LISTENER") or "shared",
        ws_client_token=os.environ.get("LING_ONEBOT_WS_CLIENT_TOKEN") or None,
        api_base=os.environ.get("LING_ONEBOT_API_BASE", "http://127.0.0.1:5700"),
        access_token=os.environ.get("LING_ONEBOT_ACCESS_TOKEN") or None,
        secret=os.environ.get("LING_ONEBOT_SECRET") or None,
        source_ips=(os.environ.get("LING_ONEBOT_SOURCE_IPS") or "").strip(),
        self_id=os.environ.get("LING_ONEBOT_SELF_ID") or None,
        instance_id=os.environ.get("LING_ONEBOT_INSTANCE_ID", "onebot-default"),
        supports_group=os.environ.get("LING_ONEBOT_SUPPORTS_GROUP", "1") == "1",
        supports_proactive=os.environ.get("LING_ONEBOT_PROACTIVE", "1") == "1",
        media_allowed_hosts=hosts or DEFAULT_MEDIA_HOSTS,
        # WS 默认只监听本机；跨容器连接需显式修改监听地址。
        ws_host=os.environ.get("LING_ONEBOT_WS_HOST", "127.0.0.1"),
        forward_parse_enabled=os.environ.get("LING_ONEBOT_FORWARD_PARSE_ENABLED", "1") == "1",
        forward_max_nodes=int(os.environ.get("LING_ONEBOT_FORWARD_MAX_NODES") or "20"),
        emoji_like_enabled=os.environ.get("LING_ONEBOT_EMOJI_LIKE_ENABLED", "1") == "1",
        poke_bystander_enabled=os.environ.get("LING_ONEBOT_POKE_BYSTANDER_ENABLED", "0") == "1",
        sticker_collect_mode=os.environ.get("LING_ONEBOT_STICKER_COLLECT_MODE") or "review",
        sticker_min_seen=int(os.environ.get("LING_ONEBOT_STICKER_MIN_SEEN") or "2"),
        sticker_daily_quota=int(os.environ.get("LING_ONEBOT_STICKER_DAILY_QUOTA") or "30"),
        sticker_group_whitelist=os.environ.get("LING_ONEBOT_STICKER_GROUP_WHITELIST") or "",
    )


def build_onebot_connector() -> ChannelConnector:
    from connectors.onebot.connector import OneBotV11Connector

    return OneBotV11Connector(onebot_config())


def qqbot_config(settings: object | None = None):  # noqa: ANN201
    """从 Settings 读 QQ 官方机器人配置。

    与其他渠道不同，这里**从 Settings 读而不是直接读 os.environ**：
    qqbot 有 10 多个相关变量（沙箱/基址/token 端点/签名密钥/配额），
    散在两处解析必然漂；Settings 已经是环境变量的唯一解析点。
    ``settings`` 参数让测试/多实例场景能显式传入，而不是依赖进程全局。
    """
    from connectors.qqbot.settings import DEFAULT_TOKEN_URL, QQBotConfig

    if settings is None:
        from ling.config import get_settings

        settings = get_settings()
    get = lambda name: getattr(settings, name)  # noqa: E731 - 局部取值器，读起来更短

    return QQBotConfig(
        app_id=get("qqbot_app_id") or "",
        client_secret=get("qqbot_client_secret") or "",
        instance_id=get("qqbot_instance_id") or "qqbot-default",
        sandbox=bool(get("qqbot_sandbox")),
        api_base=get("qqbot_api_base") or None,
        token_url=get("qqbot_token_url") or DEFAULT_TOKEN_URL,
        bot_secret=get("qqbot_bot_secret") or None,
        webhook_public_key_hex=get("qqbot_webhook_public_key") or None,
        allow_unsigned_validation=bool(get("qqbot_allow_unsigned_validation")),
        supports_proactive=bool(get("qqbot_proactive")),
        supports_group=bool(get("qqbot_supports_group")),
        own_group_recall=bool(getattr(settings, "qqbot_own_group_recall", False)),
        official_scopes=frozenset(s.strip() for s in os.getenv("LING_QQBOT_OFFICIAL_SCOPES", "").split(",") if s.strip()),
        accept_full_group=bool(getattr(settings, "qqbot_accept_full_group", False)),
    )


def build_qqbot_connector(settings: object | None = None) -> ChannelConnector:
    from connectors.qqbot.connector import QQBotConnector

    return QQBotConnector(qqbot_config(settings))


def qqbot_enabled(settings: object | None = None) -> bool:
    """默认实例的渠道开关，供兼容调用方读取。"""
    if settings is None:
        from ling.config import get_settings

        settings = get_settings()
    return bool(getattr(settings, "qqbot_enabled", False))


def proactive_connector() -> ChannelConnector | None:
    """返回**能主动推送**的连接器；没有就返回 None。

    只筛选已接入且未禁用主动联系的渠道，具体目标和实际回执仍由投递核实。

    OneBot 优先（现有部署走它），其次 QQ 官方机器人——后者默认不允许
    主动推送，只有显式配置 ``LING_QQBOT_PROACTIVE=1`` 才会被选中。
    """
    for build in (build_onebot_connector, build_qqbot_connector):
        try:
            connector = build()
        except Exception:  # noqa: BLE001 - 单个渠道构造失败不该让整条判定失败
            continue
        caps = connector.capabilities()
        if caps.enabled and caps.supports_proactive:
            return connector
    return None


def proactive_connector_status(app: Any | None = None) -> tuple[ChannelConnector | None, str | None]:
    """返回 (连接器, 不可用的**精确原因**)。

    区分接入未就绪、已有配置限制主动联系和官方平台授权不足。
    """
    if app is not None:
        runtime = getattr(app.state, "connector_runtime", None)
        problems = []
        for connector in runtime.connectors() if runtime is not None else ():
            problem = delivery_blocker(connector, proactive=True)
            if not problem:
                return connector, None
            problems.append(problem)
        return None, "；".join(dict.fromkeys(problems)) or "没有已加载的连接，请核对接入设置"

    # **两个渠道都要如实报**。
    #
    # 原来只查 OneBot：部署实例上 qqbot 明明配好了（只是平台没给主动权限），
    # 界面却只说「OneBot 连接器已禁用」。用户会去配 OneBot，然后照样发不出去，
    # 而另一个渠道的平台权限和收件人选择也可能阻止投递。
    reasons: list[str] = []

    try:
        onebot = build_onebot_connector()
    except Exception as exc:  # noqa: BLE001 - 构造失败按"没配好"处理
        onebot = None
        reasons.append(f"OneBot 连接器不可用（{type(exc).__name__}），先检查连接配置")
    if onebot is not None:
        caps = onebot.capabilities()
        if caps.enabled and caps.supports_proactive:
            return onebot, None
        if not caps.enabled:
            reasons.append("OneBot 连接器未就绪，请检查 LING_QQ_ENABLED 和发送地址")
        else:
            reasons.append("OneBot 已限制主动联系（LING_ONEBOT_PROACTIVE=0）")

    qqconn, qqreason = qqbot_connector_status()
    if qqconn is not None:
        return qqconn, None
    if qqreason:
        reasons.append(qqreason)

    return None, "；".join(reasons) if reasons else "没有可用的主动推送渠道"


def qqbot_connector_status() -> tuple[ChannelConnector | None, str | None]:
    """QQ 官方机器人的 (连接器, 不可用原因)。

    只检查官方 App 的本地配置。执行时还要核对当前目标的许可与平台回执。
    """
    try:
        connector = build_qqbot_connector()
    except Exception as exc:  # noqa: BLE001 - 构造失败按"没配好"处理
        return None, f"QQ 官方机器人连接器不可用（{type(exc).__name__}）"
    caps = connector.capabilities()
    if not caps.enabled:
        return (
            None,
            "QQ 官方机器人凭据不全（LING_QQBOT_APP_ID / LING_QQBOT_CLIENT_SECRET）",
        )
    if not caps.supports_proactive:
        return (
            None,
            "QQ 官方机器人未启用主动推送，请先核对开放平台权限及收件人设置",
        )
    return connector, None


__all__ = [
    "build_onebot_connector",
    "build_qqbot_connector",
    "onebot_config",
    "proactive_connector",
    "proactive_connector_status",
    "qqbot_config",
    "qqbot_connector_status",
    "qqbot_enabled",
]


def connector_for_instance(app: Any, scope: str, instance_id: str = "default") -> ChannelConnector | None:
    """按目录中的稳定身份选择本进程的连接器。"""
    state = app.state
    if instance_id == "default":
        legacy = getattr(state, f"{scope}_connector", None)
        if legacy is not None and getattr(legacy, "_ling_runtime_active", True) is not False:
            return legacy
    runtime = getattr(state, "connector_runtime", None)
    if runtime is not None:
        return runtime.connector(scope, instance_id)
    return None


def connector_for_namespace(app: Any, scope: str, namespace: str) -> ChannelConnector | None:
    """账号、回执及音频来源使用账号命名空间选择同一实例。"""
    legacy = getattr(app.state, f"{scope}_connector", None)
    if (legacy is not None and getattr(legacy, "instance_id", None) == namespace
            and getattr(legacy, "_ling_runtime_active", True) is not False):
        return legacy
    runtime = getattr(app.state, "connector_runtime", None)
    return runtime.for_namespace(namespace, scope) if runtime is not None else None


async def load_window_connector(
    channel: str,
    window_ref: str,
    *,
    instance_key: tuple[str, str] | None = None,
) -> ChannelConnector | None:
    """worker 从当前已发布配置构造窗口所属实例，停用或删除后拒绝投递。"""
    if channel not in {"", "onebot", "qqbot"}:
        return None
    if instance_key is not None:
        scope, instance_id = instance_key
        if scope not in {"onebot", "qqbot"} or (channel and channel != scope) or not instance_id:
            return None
    from sqlalchemy import select

    from ling.config import get_settings
    from ling.infra.db import session_scope
    from ling.infra.models import DEFAULT_INSTANCE_ID, ConnectorInstance
    from ling.infra.security import SecretBox
    from ling.settings import connector_overrides as ov

    namespace = window_ref.split(":", 1)[0]
    settings = get_settings()
    async with session_scope() as session:
        protocols = (channel,) if channel else ("onebot", "qqbot")
        rows = list((await session.execute(select(ConnectorInstance).where(
            ConnectorInstance.scope.in_(protocols),
        ))).scalars())
        ids = [(row.scope, row.instance_id) for row in rows
               if row.enabled and row.deleted_at is None]
        for protocol in protocols:
            if not any(row.scope == protocol and row.instance_id == DEFAULT_INSTANCE_ID
                       for row in rows):
                ids.append((protocol, DEFAULT_INSTANCE_ID))
        if instance_key is not None:
            ids = [key for key in ids if key == instance_key]
        connector: ChannelConnector
        box = SecretBox(settings)
        for channel, instance_id in ids:
            config = await ov.resolve_field_values(
                session, scope=channel, instance_id=instance_id, settings=settings,
                box=box, include_secrets=True,
                onebot=onebot_config() if channel == "onebot" else None,
            )
            values = config.fields_by_key()
            if str(values.get(f"LING_{channel.upper()}_INSTANCE_ID") or "") != namespace:
                continue
            if channel == "onebot":
                from connectors.onebot.connector import OneBotV11Connector

                from ling.capabilities.onebot_ipc_client import worker_connector

                bot_instance = OneBotV11Connector(ov.build_onebot_config_from(values))
                if bot_instance.single_ws:
                    if settings.node_role != "hub" or not bot_instance.configured_account_id:
                        return None
                    connector = await worker_connector(
                        bot_instance, settings, instance_id, config.generation, values,
                    )
                else:
                    connector = bot_instance
            else:
                if not config.flag("LING_QQBOT_ENABLED"):
                    return None
                from connectors.qqbot.connector import QQBotConnector
                from connectors.qqbot.evidence import scope as official_scope

                bot = QQBotConnector(ov.build_qqbot_config_from(values))
                bot._official_binding = official_scope(settings.actor_id, instance_id, bot.configured_account_id)
                bot._qq_ref_box = box
                connector = bot
            setattr(connector, "_ling_instance_key", (channel, instance_id))  # noqa: B010 - runtime metadata
            setattr(connector, "_ling_config_generation", config.generation)  # noqa: B010 - runtime metadata
            return connector
    return None


async def channel_connectivity(session, *, settings: object, app: Any) -> list[dict]:
    """汇总非删除实例的已发布配置与当前运行能力，供总览展示。"""
    from sqlalchemy import select

    from ling.infra.models import DEFAULT_INSTANCE_ID, ConnectorInstance
    from ling.settings import connector_overrides as ov

    rows = list((await session.execute(select(ConnectorInstance).where(
        ConnectorInstance.scope.in_(("onebot", "qqbot")),
    ))).scalars())
    runtime = getattr(app.state, "connector_runtime", None)
    result = []
    for scope in ("qqbot", "onebot"):
        ids = [row.instance_id for row in rows if row.scope == scope and row.deleted_at is None]
        if not any(row.scope == scope and row.instance_id == DEFAULT_INSTANCE_ID for row in rows):
            ids.append(DEFAULT_INSTANCE_ID)
        configured = False
        for instance_id in ids:
            resolved = await ov.resolve_field_values(
                session, scope=scope, instance_id=instance_id, settings=settings,
            )
            fields = resolved.fields
            if scope == "qqbot":
                configured |= (fields["LING_QQBOT_APP_ID"].configured
                               and fields["LING_QQBOT_CLIENT_SECRET"].configured)
            else:
                configured |= bool(resolved.text("LING_ONEBOT_TRANSPORT") in {"reverse_ws", "forward_ws", "http"}
                                   or fields["LING_ONEBOT_WS_URL"].configured
                                   or fields["LING_ONEBOT_SECRET"].configured
                                   or resolved.text("LING_ONEBOT_SOURCE_IPS")
                                   or resolved.text("LING_ONEBOT_WS_PORT"))
        connectors = runtime.connectors(scope) if runtime is not None else ()
        from ling.capabilities.onebot_ipc_client import worker_status

        problems = []
        proactive_ready = False
        for connector in connectors:
            problem = delivery_blocker(connector, proactive=True)
            if not problem and getattr(connector, "single_ws", False):
                worker = worker_status(app, connector._ling_instance_key[1])
                if worker != "ready":
                    problem = {"disconnected": "后台发送连接已断开",
                               "incompatible": "后台发送服务版本不兼容"}.get(worker, "后台发送连接待核验")
            if not problem:
                proactive_ready = True
                break
            problems.append(problem)
        if not proactive_ready and not problems:
            if not configured:
                problems.append("尚未配置接入，无法主动推送")
            elif ids and all(any(
                row.scope == scope and row.instance_id == instance and not row.enabled for row in rows
            ) or runtime and runtime.local_state(scope, instance) == "disabled" for instance in ids):
                problems.append("连接已停用，无法主动推送")
            else:
                problems.append("连接尚未加载，无法主动推送")
        result.append({
            "channel": scope,
            "configured": configured,
            "reason": "" if configured else "尚未配置接入凭据",
            "proactive_ready": proactive_ready,
            "proactive_reason": "" if proactive_ready else "；".join(dict.fromkeys(problems)),
        })
    return result
