"""配置与引导设置。

环境变量只负责**启动必需项**（数据库、管理员引导、根加密密钥、监听端口）；
日常模型设置由 ConfigService 在数据库中维护，环境变量不是第二套覆盖层。
"""

from __future__ import annotations

import logging
import os
from dataclasses import dataclass, field
from functools import lru_cache
from pathlib import Path
from typing import Literal

from sqlalchemy.engine import make_url
from sqlalchemy.exc import ArgumentError

REPO_ROOT = Path(__file__).resolve().parents[2]

# 用户时区的**默认值**（IANA 名）。
#
# 为什么默认不是 UTC：不设时区时 `proactive` 会拒绝判断勿扰时段、整条主动
# 联系停掉；而绝大多数部署的用户就在东八区。默认值必须是一个**真实可用**的
# 时区，不能是"未知"——"未知"最终只会退化成某个没人检查的兜底（原来就是 UTC）。
#
# 这个常量只是默认值，不是解析规则。解析优先级（DB 偏好 > 环境变量 > 这里）
# 只有一份实现：`ling/settings/user_preferences.py`。
DEFAULT_USER_TIMEZONE = "Asia/Shanghai"


def _bool(name: str, default: bool) -> bool:
    raw = os.environ.get(name)
    if raw is None:
        return default
    return raw.strip().lower() in {"1", "true", "yes", "on"}


def _int(name: str, default: int) -> int:
    raw = os.environ.get(name)
    if raw is None or not raw.strip():
        return default
    return int(raw)


def _onebot_port() -> int | None:
    # 只有独立监听和旧组合会使用它。原始值由接入器按生效配置校验，
    # 休眠的旧端口配置不应导致整个 API 在读取 Settings 时退出。
    raw = os.environ.get("LING_ONEBOT_WS_PORT")
    try:
        return int(raw) if raw else None
    except ValueError:
        return None


def _node_role() -> Literal["hub", "edge"]:
    raw = (os.environ.get("LING_NODE_ROLE") or "hub").strip().lower()
    if not raw:
        return "hub"
    if raw == "hub":
        return "hub"
    if raw == "edge":
        return "edge"
    raise ValueError(f"LING_NODE_ROLE 必须为 'hub' 或 'edge'，收到: {raw!r}")


def warn_deprecated_env() -> None:
    # 从首次发布此变更起至少保留两个小版本；不再解析或记录旧值。
    if "LING_OBSERVE_WINDOW_MESSAGES" in os.environ:
        logging.getLogger(__name__).warning(
            "LING_OBSERVE_WINDOW_MESSAGES 已弃用且不再生效，请从环境变量或 .env 中删除。"
        )


def require_database_url(value: str | None) -> str:
    """确认数据库来源明确，失败时不展示连接地址或凭据。"""
    if value is None or not value.strip():
        raise RuntimeError(
            "未设置 LING_DATABASE_URL。请明确配置现有 PostgreSQL 数据库地址，"
            "例如 postgresql+asyncpg://用户:密码@主机:5432/数据库。"
            "如果此前使用 SQLite（例如 .data/ling.db），请先备份并确认数据迁移方案，"
            "切换 PostgreSQL 不会自动迁移或删除旧数据库。"
        )
    try:
        url = make_url(value)
    except (ArgumentError, ValueError):
        raise RuntimeError(
            "LING_DATABASE_URL 格式无效。请填写有效的数据库连接地址，"
            "例如 postgresql+asyncpg://用户:密码@主机:5432/数据库。"
        ) from None
    if url.get_backend_name() != "postgresql":
        raise RuntimeError(
            "LING_DATABASE_URL 必须指向 PostgreSQL。"
            "如果此前使用 SQLite，请保留并备份原数据库文件及密钥，"
            "确认数据迁移方案后再切换；回退时使用旧版本和原配置。"
        )
    if url.drivername == "postgresql":
        return value.replace("postgresql://", "postgresql+asyncpg://", 1)
    if url.drivername != "postgresql+asyncpg":
        raise RuntimeError(
            "LING_DATABASE_URL 的 PostgreSQL 驱动不受支持。"
            "请使用 postgresql:// 或 postgresql+asyncpg:// 地址。"
        )
    return value


@dataclass(frozen=True)
class Settings:
    """进程级启动配置（不含日常业务设置）。"""

    # 运行环境
    env: str = field(default_factory=lambda: os.environ.get("LING_ENV", "dev"))
    # 节点角色：hub（主节点，连接外部机器人渠道）或 edge（个人边缘节点，跳过外部机器人连接）
    node_role: Literal["hub", "edge"] = field(default_factory=_node_role)
    data_dir: Path = field(
        default_factory=lambda: Path(os.environ.get("LING_DATA_DIR", REPO_ROOT / ".data"))
    )
    host: str = field(default_factory=lambda: os.environ.get("LING_HOST", "127.0.0.1"))
    port: int = field(default_factory=lambda: _int("LING_PORT", 8080))

    # 数据库连接必须显式提供，避免遗漏配置时连接到另一份数据。
    database_url: str = field(
        default_factory=lambda: require_database_url(os.environ.get("LING_DATABASE_URL"))
    )
    # 测试隔离：把连接固定到一个 schema（仅 PostgreSQL 生效）
    db_search_path: str | None = field(
        default_factory=lambda: os.environ.get("LING_DB_SEARCH_PATH") or None
    )

    # 引导管理员
    bootstrap_admin_user: str = field(
        default_factory=lambda: os.environ.get("LING_BOOTSTRAP_ADMIN", "ling")
    )
    bootstrap_admin_password: str = field(
        default_factory=lambda: os.environ.get("LING_BOOTSTRAP_ADMIN_PASSWORD", ""), repr=False
    )
    bootstrap_admin_temporary: bool = field(
        default_factory=lambda: _bool("LING_BOOTSTRAP_ADMIN_TEMPORARY", False)
    )

    # 根加密密钥（用于加密供应商密钥）。缺省时使用数据目录下的本地文件，
    # 生产必须通过 Docker secret / 环境注入。
    root_key: str = field(default_factory=lambda: os.environ.get("LING_ROOT_KEY", ""))
    brave_search_api_key: str = field(
        default_factory=lambda: os.environ.get("LING_BRAVE_SEARCH_API_KEY", "").strip(),
        repr=False,
    )

    # 会话 cookie
    cookie_name: str = field(default_factory=lambda: os.environ.get("LING_COOKIE_NAME", "ling_sid"))
    session_ttl_seconds: int = field(default_factory=lambda: _int("LING_SESSION_TTL", 60 * 60 * 24 * 14))
    cookie_secure: bool = field(default_factory=lambda: _bool("LING_COOKIE_SECURE", False))
    # 告警推送目标（通用 webhook，POST JSON）。留空则不推送，只保留查询端点。
    alert_webhook_url: str = field(
        default_factory=lambda: os.environ.get("LING_ALERT_WEBHOOK_URL", "")
    )

    # 测试/开发模式：允许 fake provider 与测试登录
    test_mode: bool = field(default_factory=lambda: _bool("LING_TEST_MODE", True))
    agenda_observation_enabled: bool = field(
        default_factory=lambda: _bool("LING_AGENDA_OBSERVATION_ENABLED", True),
    )

    # New autonomous-life decisions remain opt-in during a reversible rollout.
    autonomous_life_enabled: bool = field(
        default_factory=lambda: _bool("LING_AUTONOMOUS_LIFE_ENABLED", False),
    )
    life_motives_enabled: bool = field(
        default_factory=lambda: _bool("LING_LIFE_MOTIVES_ENABLED", False),
    )

    # 角色默认身份（单角色）
    actor_id: str = field(default_factory=lambda: os.environ.get("LING_ACTOR_ID", "actor_ling"))
    persona_id: str = field(default_factory=lambda: os.environ.get("LING_PERSONA_ID", "persona_ling"))
    # **用户**的时区（IANA 名，如 Asia/Shanghai），用于"勿扰时段"和
    # "今日已主动发了几个"这类按当地作息判断的逻辑。
    #
    # 不设默认值、不猜：猜错会让勿扰时段在错误的时间生效（东八区用户
    # 会变成"白天静音、深夜可以打扰"），而这种错很隐蔽——用户只会觉得
    # "她怎么这个点找我"。未设置时 `gate()` 会明说按 UTC 算。
    # 群里回复时是否 @ 发言人。
    #
    # 默认开：群里同时好几个人说话时，"回你"三个字谁也听不懂是对谁说的，
    # 真人会用 @ 消歧。这**不是礼貌问题，是可理解性**。
    # 觉得太吵可以关掉。
    group_mention_on_reply: bool = field(
        default_factory=lambda: os.environ.get("LING_GROUP_MENTION", "1") != "0"
    )
    # Incidence-tracked OneBot instances use the normal path on a verified live connection.
    onebot_intake_locked: frozenset[str] = field(
        default_factory=lambda: frozenset(
            v.strip() for v in os.environ.get("LING_ONEBOT_INTAKE_LOCKED_INSTANCES", "").split(",")
            if v.strip()
        )
    )
    onebot_recovery_instances: frozenset[str] = field(
        default_factory=lambda: frozenset(
            value.strip() for value in os.environ.get("LING_ONEBOT_RECOVERY_INSTANCES", "").split(",")
            if value.strip()
        )
    )
    # Optional isolated fresh-mention route; never enables a transport by itself.
    onebot_fresh_mention_route: str = field(
        default_factory=lambda: os.environ.get("LING_ONEBOT_FRESH_MENTION_ROUTE", "")
    )
    # 未声明接法的已有部署继续运行旧组合。只有新建向导显式选择单连接。
    onebot_transport: str = field(
        default_factory=lambda: os.environ.get("LING_ONEBOT_TRANSPORT") or "legacy"
    )
    onebot_ws_listener: str = field(
        default_factory=lambda: os.environ.get("LING_ONEBOT_WS_LISTENER") or "shared"
    )
    onebot_ws_client_token: str | None = field(
        default_factory=lambda: os.environ.get("LING_ONEBOT_WS_CLIENT_TOKEN") or None,
        repr=False,
    )
    onebot_ws_port: int | None = field(default_factory=_onebot_port)
    onebot_ws_token: str | None = field(
        default_factory=lambda: os.environ.get("LING_ONEBOT_WS_TOKEN") or None, repr=False
    )
    # OneBot 正向 WebSocket 地址（如 ws://192.0.2.10:13001）。
    # **配了它就不需要 HTTP 上报，也不需要 LING_HOST=0.0.0.0**——
    # ling 主动连出去，本机不必开放任何入站端口。
    onebot_ws_url: str | None = field(
        default_factory=lambda: os.environ.get("LING_ONEBOT_WS_URL") or None, repr=False
    )
    # Pilot ordinary OneBot group participation: explicit window allowlist + off/shadow/on.
    onebot_focused_group_mode: str = field(
        default_factory=lambda: os.environ.get("LING_ONEBOT_FOCUSED_GROUP_MODE", "off").strip()
    )
    onebot_focused_group_windows: frozenset[str] = field(
        default_factory=lambda: frozenset(
            item.strip()
            for item in os.environ.get("LING_ONEBOT_FOCUSED_GROUP_WINDOWS", "").split(",")
            if item.strip()
        )
    )
    # Shadow second opinion. No changes to phone state/read markers/sends; explicit windows only.
    phone_shadow_enabled: bool = field(
        default_factory=lambda: _bool("LING_PHONE_SHADOW_ENABLED", False)
    )
    phone_shadow_windows: frozenset[str] = field(
        default_factory=lambda: frozenset(
            item.strip()
            for item in os.environ.get("LING_PHONE_SHADOW_WINDOWS", "").split(",")
            if item.strip()
        )
    )
    # 出入许可：谁可以跟她说话。默认白名单——陌生人默认不该进对话链路。
    # 默认 `off`（谁都能说话）——这与改动前的行为一致，不悄悄改变部署表现。
    # 要收紧就显式设 `LING_ACCESS_MODE=whitelist`（dev_env.sh 里已给）。
    # 用 whitelist 当默认会让所有既有部署/测试突然拒收，那是更坏的意外。
    access_mode: str = field(
        default_factory=lambda: os.environ.get("LING_ACCESS_MODE", "off")
    )
    # 逗号分隔。**按字符串比较**：QQ 号可能带前导零，转 int 会丢。
    access_list: frozenset[str] = field(
        default_factory=lambda: frozenset(
            part.strip()
            for part in (os.environ.get("LING_ACCESS_LIST") or "").split(",")
            if part.strip()
        )
    )
    # 白名单**群**：这些群里的所有人都能进她的上下文（不主动接话），
    # 被 @ / 引用时仍可回复。
    #
    # 与 `access_list`（发送者）分开：一个是"谁"，一个是"在哪"。
    # 混成一个集合的后果是"把群号当人号加进去"，然后困惑为什么没用。
    access_groups: frozenset[str] = field(
        default_factory=lambda: frozenset(
            part.strip()
            for part in (os.environ.get("LING_ACCESS_GROUPS") or "").split(",")
            if part.strip()
        )
    )
    # 白名单拒绝是否逐条写日志。
    #
    # 默认 **True**（保持既有行为）：拒绝本身是安全边界，不该无声无息。
    # 但机器人被拉进人多的群之后，"每一条陌生群消息一条 WARNING" 会在两小时内
    # 把 500 条内存缓冲刷满，真正的故障日志被挤出去——那时你既看不到故障，
    # 也看不出有人在扫你的机器人。
    #
    # 关掉**只影响日志**，不影响拒绝：`check_access` 照常执行，消息照常不进
    # 对话链路，拒绝次数照常累加（见 `/v1/logs` 的 `denied_total`）。
    # 要的是"不刷屏但仍可观测"，不是"眼不见为净"。
    log_access_denials: bool = field(
        default_factory=lambda: _bool("LING_LOG_ACCESS_DENIALS", True)
    )
    # 用户时区的**环境变量层**。这不是唯一来源：解析优先级是
    # 数据库偏好（`user_preferences.timezone`）> 这个环境变量 >
    # `DEFAULT_USER_TIMEZONE`，唯一实现在
    # `ling/settings/user_preferences.py`。这里只负责把 env 读出来，
    # 不要在任何调用点直接 `settings.user_timezone or "UTC"`。
    user_timezone: str | None = field(
        default_factory=lambda: os.environ.get("LING_USER_TIMEZONE") or None
    )
    # 私聊里没绑定过的号是否自动注册成**独立自然人**。
    #
    # **只注册，不合并**：合并等于"认定这个号和主人是同一个人"，会共享主人的
    # 全部记忆，那是管理员在后台看过是谁之后手动做的决定
    # （`/relationships` 页的合并/拆开），不能由一条私聊自动达成。
    #
    # 默认关：白名单已经在管"谁能说话"，这一项只影响"说完之后挂在谁名下"；
    # 关掉时未绑定账号会被明确拒绝，不会留下半个身份。
    auto_register_private: bool = field(
        default_factory=lambda: os.environ.get("LING_AUTO_REGISTER_PRIVATE", "")
        .strip()
        .lower()
        in {"1", "true", "yes", "on"}
    )

    # 是否在 API 进程里跑**私聊待看票据循环**（连发合并 / 有空才回的执行者）。
    #
    # 这是进程级的"有没有人去处理票据"，不是用户偏好（偏好在已发布配置的
    # `dialogue.inbound_merge_enabled` / `reply_when_available`）。两者都满足
    # 才会把私聊消息先放进票据：**没有循环的进程绝不能延后**，否则消息收下了
    # 却永远没人看。测试环境关掉它，需要时由用例手动驱动票据。
    attention_tickets_enabled: bool = field(
        default_factory=lambda: os.environ.get("LING_ATTENTION_TICKETS", "1")
        .strip()
        .lower()
        not in {"0", "false", "no", "off"}
    )

    # 对方在聊天里分享 B 站视频时，回复前先"看"一遍（视频信息、字幕节选、热评、
    # 弹幕摘要，见 `domains/world/bili_watch.py`）。会向 B 站公开接口发请求
    # （不带任何个人信息，每天有上限）；不想对外发请求就设 LING_BILI_WATCH=0。
    bili_watch_enabled: bool = field(
        default_factory=lambda: os.environ.get("LING_BILI_WATCH", "1")
        .strip()
        .lower()
        not in {"0", "false", "no", "off"}
    )

    # 静态前端目录（构建产物）。为空表示由 Vite 开发服务器代理。
    web_dist: Path | None = field(
        default_factory=lambda: (
            Path(os.environ["LING_WEB_DIST"]) if os.environ.get("LING_WEB_DIST") else None
        )
    )

    # 单个请求体大小上限（字节）。默认 32 MiB，与原来 nginx 的
    # `client_max_body_size 32m` 对齐 —— 删掉反代之后这条限制必须由应用
    # 自己承担，否则一个超大上传就能把进程内存吃光（uvicorn 会把 body
    # 读进内存）。见 ling/api/body_limit.py。
    max_body_bytes: int = field(
        default_factory=lambda: _int("LING_MAX_BODY_BYTES", 32 * 1024 * 1024)
    )

    # --- 受控 Web 更新通道（默认关闭）---
    #
    # API 进程**不接触 Docker socket**：它只把请求写进宿主挂进来的 requests
    # 目录，并读取宿主执行器写的 status 目录。真正的部署由宿主上的
    # deploy/update/executor.py 独立完成（见 deploy/update/README.md）。
    update_enabled: bool = field(default_factory=lambda: _bool("LING_UPDATE_ENABLED", False))
    git_update_enabled: bool = field(default_factory=lambda: _bool("LING_GIT_UPDATE_ENABLED", False))
    update_requests_dir: Path = field(
        default_factory=lambda: Path(
            os.environ.get("LING_UPDATE_REQUESTS_DIR", "/run/ling-update/requests")
        )
    )
    update_status_dir: Path = field(
        default_factory=lambda: Path(
            os.environ.get("LING_UPDATE_STATUS_DIR", "/run/ling-update/status")
        )
    )

    # --- 渠道开关（默认全关：未验证的入口不向用户开放）---
    qq_enabled: bool = field(default_factory=lambda: _bool("LING_QQ_ENABLED", False))
    wechat_enabled: bool = field(default_factory=lambda: _bool("LING_WECHAT_ENABLED", False))
    onebot_image_forward_preview: bool = field(
        default_factory=lambda: _bool("LING_ONEBOT_IMAGE_FORWARD_PREVIEW", False)
    )

    # --- QQ 官方机器人（QQ 开放平台 / QQ Bot）---
    #
    # 与 OneBot 并行的另一条接入路径，默认全关：没有 app_id/secret 就什么都做不了，
    # 打开开关却没凭据只会让入站验签全部失败（而且不会有人知道原因）。
    qqbot_enabled: bool = field(default_factory=lambda: _bool("LING_QQBOT_ENABLED", False))
    qqbot_app_id: str | None = field(
        default_factory=lambda: os.environ.get("LING_QQBOT_APP_ID") or None
    )
    qqbot_client_secret: str | None = field(
        default_factory=lambda: os.environ.get("LING_QQBOT_CLIENT_SECRET") or None
    )
    # Webhook 签名密钥（开放平台里的 BotSecret）。没有它就拒绝一切入站事件——
    # 无法验签等于无法确认来源。
    qqbot_bot_secret: str | None = field(
        default_factory=lambda: os.environ.get("LING_QQBOT_BOT_SECRET") or None
    )
    # 直接给 Ed25519 公钥（hex）时优先用它验签，不再从 bot_secret 派生。
    qqbot_webhook_public_key: str | None = field(
        default_factory=lambda: os.environ.get("LING_QQBOT_WEBHOOK_PUBLIC_KEY") or None
    )
    # 实例标识：账号绑定按它隔离。openid 是**每个机器人下独立**的，
    # 两个机器人下同一个真人是两个不同 openid。
    qqbot_instance_id: str = field(
        default_factory=lambda: os.environ.get("LING_QQBOT_INSTANCE_ID", "qqbot-default")
    )
    # 沙箱环境。**默认为真**：没有正式资质时先打沙箱，避免把测试消息
    # 发给正式用户。上正式环境必须显式设 0。
    qqbot_sandbox: bool = field(default_factory=lambda: _bool("LING_QQBOT_SANDBOX", True))
    # 显式覆盖 API 基址（自建代理/平台改域名时用）
    qqbot_api_base: str | None = field(
        default_factory=lambda: os.environ.get("LING_QQBOT_API_BASE") or None
    )
    qqbot_token_url: str | None = field(
        default_factory=lambda: os.environ.get("LING_QQBOT_TOKEN_URL") or None
    )
    # 主动推送能力位。**这是平台权限探测结果，不是偏好开关**：
    # QQ 官方默认只允许被动回复，主动消息要单独申请。设成 1 但平台没开通，
    # 照样发不出去，系统会如实标记不可达。
    qqbot_proactive: bool = field(
        default_factory=lambda: _bool("LING_QQBOT_PROACTIVE", False)
    )
    qqbot_own_group_recall: bool = field(
        default_factory=lambda: _bool("LING_QQBOT_OWN_GROUP_RECALL", False)
    )
    qqbot_accept_full_group: bool = field(
        default_factory=lambda: _bool("LING_QQBOT_ACCEPT_FULL_GROUP", False)
    )
    qqbot_supports_group: bool = field(
        default_factory=lambda: _bool("LING_QQBOT_SUPPORTS_GROUP", True)
    )
    # 回调地址校验请求是否允许不带签名头。官方是否对 op=13 签名**未核实**，
    # 默认要求签名；平台不签时显式打开，而不是把验签降级成宽松通过。
    qqbot_allow_unsigned_validation: bool = field(
        default_factory=lambda: _bool("LING_QQBOT_ALLOW_UNSIGNED_VALIDATION", False)
    )
    # 现实设备/公开发布：默认关闭，需用户显式授权。
    #
    # 相机与位置**没有**对应的 Settings 开关，这是有意的：它们按**用户**
    # 授权且可撤销（`ConsentService` 的 `camera` / `location` scope，
    # 由 `PolicyGate` 硬门 `perception.camera` / `perception.location` 拦截）。
    # 再配一个进程级 env 开关只会让人以为 `LING_ALLOW_CAMERA=1` 就能开相机，
    # 而实际完全无效——两个开关里有一个是假的，比只有一个更糟。
    allow_public_publish: bool = field(
        default_factory=lambda: _bool("LING_ALLOW_PUBLIC_PUBLISH", False)
    )

    @property
    def secret_key_path(self) -> Path:
        return self.data_dir / "root.key"


@lru_cache(maxsize=1)
def get_settings() -> Settings:
    return Settings()


def reset_settings_cache() -> None:
    """测试用：环境变量改动后重新读取。"""
    get_settings.cache_clear()
