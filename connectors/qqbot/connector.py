"""QQ 官方机器人连接器：实现 ChannelConnector 端口。

## 依据

QQ 开放平台（QQ Bot）HTTP API v2（**未核实**：本仓库没有真实凭据，
下面每条都只按官方文档实现，没有与真实平台联调过）：

- 基址：正式 ``https://api.sgroup.qq.com``，沙箱 ``https://sandbox.api.sgroup.qq.com``
- 鉴权：``app_id`` + ``client_secret`` 换 ``access_token``（约 7200 秒），
  之后请求带 ``Authorization: QQBot <access_token>``
- 发消息：``POST /v2/users/{openid}/messages``、``POST /v2/groups/{group_openid}/messages``
  带 ``msg_id``（被动回复）+ ``msg_seq``；返回 ``{"id": "...", "timestamp": "..."}``
- 入站：Webhook 回调，Ed25519 签名（``X-Signature-Ed25519`` + ``X-Signature-Timestamp``，
  签名内容 ``timestamp + body``）

## 三条不可越过的限制（必须体现在代码里，不能假装没有）

1. **被动回复有次数与时效**：一条用户消息只允许有限次回复、且只在一段时间内有效。
   超出后平台要么报错要么不投递。所以本连接器按消息记窗口与配额，
   超了就当成主动推送处理。
2. **主动消息取决于平台权限和收件人设置**。默认 ``supports_proactive=False``：
   没有窗口时**直接拒绝并说明原因**，绝不敢发出去再"看起来成功了"。
3. **openid 不是 QQ 号**。它是每个机器人下独立的用户标识，也拿不到 QQ 号。
   身份键用 openid，不去猜、不去反查。

## 与 OneBot 的关系

协议完全不同（openid vs QQ 号、msg_id 被动回复 vs 直接发、签名 vs token），
所以是**独立连接器**；但收到 payload 之后的一切（白名单、去重、身份、决策、
投递）都走 ``ling.kernel.inbound_intake``，与 OneBot 共用同一套。
"""

from __future__ import annotations

import hashlib
import json
import logging
import re
import time
from collections import OrderedDict
from collections.abc import Awaitable, Callable
from copy import copy
from dataclasses import dataclass, replace
from datetime import UTC, datetime
from typing import Any

import httpx

from connectors.qq_auth import request_token
from ling.contracts.v1 import (
    CapabilityDescriptor,
    DeliveryReceipt,
    DeliveryState,
    InputPart,
    InteractionEnvelope,
    Modality,
    OutboundRecallState,
    RecallReceipt,
    new_id,
)
from ling.ports.channel import (
    ChannelConnector,
    ChannelError,
    ChannelErrorKind,
    GroupHistoryAssertion,
    OutboundMessage,
    RecallRequest,
    ReceiptQuery,
)

from .media import upload_body
from .message import (
    EVENT_GROUP_MESSAGE_CREATE,
    build_message_body,
    media_marker,
    parse_inbound_event,
    send_path,
    split_text,
    strip_mentions,
    target_from_window,
    window_ref_for,
)
from .settings import QQBotConfig
from .surfaces import NATIVE, guild_message, target

logger = logging.getLogger("ling.connectors.qqbot")

# Webhook 签名的重放窗口（秒）。平台会带 event_ts，超过这个窗口的请求一律拒绝，
# 避免有人录下一条合法请求反复重放。
_REPLAY_WINDOW_SECONDS = 300

# 腾讯的 2 分钟从发送算。保守使用请求开始时刻（不是回执到达时刻）。
_RECALL_SECONDS = 120
_QQ_SEGMENT = re.compile(r"[A-Za-z0-9_-]{1,128}")
_RECALL_HISTORY = 4096


@dataclass(frozen=True)
class _PassiveWindow:
    """一条用户消息开启的被动回复窗口。"""

    msg_id: str
    opened_at: float
    # 已经用这条 msg_id 回过几次。平台按次数记账，我们必须自己记，
    # 否则会一直发到平台报错为止（用户侧看到的是"突然不回了"）。
    used: int = 0
    # 群聊还是单聊：官方的窗口时长与可回复次数**两者不同**
    # （单聊 60 分钟 / 4 次，群聊 5 分钟 / 5 次），所以窗口必须记场景。
    is_group: bool = False


class QQBotConnector(ChannelConnector):
    """QQ 官方机器人连接器。"""

    connector_id = "qqbot"

    def __init__(
        self,
        config: QQBotConfig,
        *,
        http: httpx.AsyncClient | None = None,
        now: Callable[[], float] | None = None,
    ) -> None:
        self._config = config
        self.instance_id = config.instance_id
        self._http = http
        self._owns_http = http is None
        # 注入时钟：token 过期与被动窗口都是时间相关逻辑，
        # 测试必须能不睡觉就把时间推过去（否则只能靠 sleep 或改私有字段）。
        self._now = now or time.monotonic
        self._token: str | None = None
        self._token_expires_at = 0.0
        # 观测用：换过几次 token。排查"是不是每次都重新鉴权"靠它。
        self.token_refreshes = 0
        self.last_error: str | None = None
        # 窗口 → 被动回复窗口。**只在进程内存里**：多副本部署时，
        # 若回复由另一个副本发出，本副本没有窗口，会退化成"需要主动推送权限"
        # 并如实拒绝（见 settings 与 docs 的限制说明）。
        self._official_binding: Any = None
        self._qq_ref_box: Any = None
        self._event_native: OrderedDict[str, str] = OrderedDict()
        self._passive: dict[str, _PassiveWindow] = {}
        self._recent_windows: OrderedDict[tuple[str, str], None] = OrderedDict()
        self._own_group_sends: OrderedDict[tuple[str, str], float] = OrderedDict()

    @property
    def config(self) -> QQBotConfig:
        """只读访问配置。路由层要判断"回调校验是否允许不签名"等策略，
        从连接器问比再从环境变量读一遍可靠。"""
        return self._config

    # ------------------------------------------------------------ 鉴权

    async def access_token(self, *, force: bool = False) -> str:
        """取 access_token，**提前**刷新而不是等 401。

        401 的代价是一次失败的发送（用户看得见的丢消息）；提前刷新只是
        多一次无副作用的请求。所以缓存到期前 ``token_refresh_margin_seconds``
        就换新的。
        """
        margin = self._config.token_refresh_margin_seconds
        if (
            not force
            and self._token
            and self._now() < self._token_expires_at - margin
        ):
            return self._token
        return await self._refresh_token()

    async def _refresh_token(self) -> str:
        client, owns = self._client()
        try:
            token, expires_in = await request_token(
                client, self._config.token_url, self._config.app_id, self._config.client_secret,
            )
        finally:
            if owns:
                await client.aclose()
        self._token = token
        # 至少给 60 秒有效期，避免平台返回极小值导致每次调用都重新换 token
        self._token_expires_at = self._now() + max(60, expires_in)
        self.token_refreshes += 1
        return self._token

    def _client(self) -> tuple[httpx.AsyncClient, bool]:
        """返回 (客户端, 是否本次新建)。新建的调用方负责关闭。"""
        if self._http is not None:
            return self._http, False
        return httpx.AsyncClient(timeout=self._config.timeout_seconds), True

    async def close(self) -> None:
        if self._owns_http and self._http is not None:
            await self._http.aclose()
            self._http = None

    # ------------------------------------------------------------ 出站

    async def send(self, message: OutboundMessage) -> DeliveryReceipt:
        return await self.send_with_reservation(message, None)

    async def send_with_reservation(
        self, message: OutboundMessage, reserve: Callable[[str], Awaitable[bool]] | None,
    ) -> DeliveryReceipt:
        """发送一条消息。**没有窗口又没主动权限时必须失败，不能假装送达。**"""
        authority = target(message.window_ref, self.instance_id)
        if authority.surface.startswith("guild_"):
            if authority.surface not in self.config.official_scopes:
                raise ChannelError(ChannelErrorKind.unsupported, "本实例未开通对应频道产品")
            if message.media_refs or message.attachments or not 0 < len(message.text.strip()) <= self.config.max_text_length:
                raise ChannelError(ChannelErrorKind.unsupported, "频道回复仅支持有效纯文本")
            passive = await self._claim_passive(message.window_ref, message.reply_to, reserve)
            if not passive:
                raise self._reply_problem(message, ChannelErrorKind.rejected)
            result = await self._post(authority.path + "/messages", {"content": message.text, "msg_id": passive[0]})
            mid = result.get("id") if isinstance(result, dict) else None
            if not isinstance(mid, str) or not NATIVE.fullmatch(mid):
                raise ChannelError(ChannelErrorKind.uncertain, "频道消息缺少原生回执")
            if authority.surface == "guild_dm" and "guild_recall" in self.config.official_scopes:
                self._own_group_sends[(message.window_ref,mid)] = time.monotonic()
                while len(self._own_group_sends) > _RECALL_HISTORY:
                    self._own_group_sends.popitem(last=False)
            return DeliveryReceipt(receipt_id=new_id("rcpt"), operation_id=message.operation_id, channel=self.connector_id,
                                   state=DeliveryState.delivered, platform_message_id=mid, observed_at=datetime.now(UTC),
                                   detail="QQ 频道消息已受理")
        is_group, target_id = target_from_window(message.window_ref)
        if not message.window_ref.startswith(self.instance_id + ":") or not re.fullmatch(
            r"[A-Za-z0-9_-]{1,128}", target_id
        ):
            raise ChannelError(ChannelErrorKind.rejected, "QQ 目标不是本连接实例的有效会话")
        if is_group and not self._config.supports_group:
            raise ChannelError(ChannelErrorKind.unsupported, "此 QQ 实例未启用群聊")
        has_media = bool(message.media_refs or message.attachments)
        if has_media and not self._config.supports_media:
            raise ChannelError(ChannelErrorKind.unsupported, "此 QQ 实例未启用富媒体")
        upload = upload_body(message, self.config.official_scopes) if has_media else None
        if not upload and not message.text.strip():
            raise ChannelError(ChannelErrorKind.rejected, "消息正文为空，未发送")

        if len(message.text) > self._config.max_text_length:
            # 单条超限必须由调用方先分片（render_output / plan_parts）。
            # 这里静默截断会让用户只看半句话、本地却记成已送达。
            raise ChannelError(
                ChannelErrorKind.unsupported,
                f"文本超出单条上限（{len(message.text)} > {self._config.max_text_length}），"
                "应先分片再发送",
            )

        # 配额在**发送前**记账：宁可多发失败时白耗一次额度，
        # 也不让两条并发回复拿到同一个 msg_seq（平台会按重复回复拒绝）。
        known = self._passive.get(message.window_ref)
        if upload is not None and message.reply_to and (not known or known.msg_id != message.reply_to):
            raise ChannelError(ChannelErrorKind.rejected, "富媒体被动回复凭据不属于此目标的当前窗口")
        passive = await self._claim_passive(message.window_ref, message.reply_to, reserve)
        if passive is None and self._config.supports_proactive:
            from .evidence import push_allowed

            if message.reply_to:
                raise self._reply_problem(message, ChannelErrorKind.unauthorized)
            if not await push_allowed(self, message.window_ref):
                raise ChannelError(
                    ChannelErrorKind.unauthorized, "当前收件人没有有效的主动推送许可", reason="push_permission"
                )
        if passive is None and not self._config.supports_proactive:
            raise self._reply_problem(message, ChannelErrorKind.unsupported)

        msg_id, msg_seq = passive if passive else (None, None)
        path = send_path(is_group=is_group, target_id=target_id)
        media = None
        if upload is not None:
            # Stage only after the same destination's send authority was checked.
            # Staging is not a message receipt, and no bytes/file_info go in diagnostics.
            staged = await self._post(path.removesuffix("/messages") + "/files", upload)
            info = staged.get("file_info") if isinstance(staged, dict) else None
            if not isinstance(info, str) or not info.strip():
                raise ChannelError(ChannelErrorKind.rejected, "QQ 富媒体上传缺少 file_info，未发送")
            media = {"file_info": info}
        body = build_message_body(
            message.text,
            msg_id=msg_id,
            msg_seq=msg_seq,
            msg_type=7 if media else self._config.msg_type,
            media=media,
        )

        sent_after = self._now()
        data = await self._post(path, body)

        platform_message_id = None
        if isinstance(data, dict):
            mid = data.get("id")
            if isinstance(mid, (str, int)) and not isinstance(mid, bool) and NATIVE.fullmatch(str(mid)):
                platform_message_id = str(mid)
        if not platform_message_id:
            # 200 但没有消息 id：平台说受理了但我们拿不到可对账的凭据。
            # 不能记成 delivered——这正是"假装送达"的入口。
            raise ChannelError(
                ChannelErrorKind.uncertain,
                "平台返回 200 但缺少有效消息 id，投递结果未知",
            )
        if self.supports_recall_in(is_group=is_group):
            key = (message.window_ref, platform_message_id)
            # Never renew or reopen eligibility if a platform id is ever repeated.
            self._own_group_sends.setdefault(key, sent_after)
            while len(self._own_group_sends) > _RECALL_HISTORY:
                self._own_group_sends.popitem(last=False)
        return DeliveryReceipt(
            receipt_id=new_id("rcpt"),
            operation_id=message.operation_id,
            channel=self.connector_id,
            # 与 onebot 保持一致：拿到平台消息 id 就记 delivered。
            # 两条渠道对"同一个事实"用同一个状态名，否则以后对账时
            # 要记两套规则。
            state=DeliveryState.delivered,
            platform_message_id=platform_message_id,
            observed_at=datetime.now(UTC),
            detail=(
                f"QQ 平台已受理（被动回复，msg_id={msg_id} seq={msg_seq}）"
                if msg_id
                else "QQ 平台已受理（主动推送）"
            ),
        )

    async def _post(self, path: str, body: dict) -> object:
        """带 token 的 POST，含一次 401 重试。"""
        return await self._request_with_retry("POST", path, body, allow_retry=True)

    async def api_get(self, path: str) -> object:
        """带 token 的 GET（网关地址等只读接口）。

        与发送共用同一套鉴权、401 刷新重试与失败分类：读接口失败也要
        给出可判定的种类，不能只在发送路径上做分类。
        """
        return await self._request_with_retry("GET", path, None, allow_retry=True)

    async def _request_with_retry(
        self, method: str, path: str, body: dict | None, *, allow_retry: bool, with_status: bool = False
    ) -> object:
        token = await self.access_token()
        url = f"{self._config.base_url}{path}"
        client, owns = self._client()
        try:
            headers = {
                "Authorization": f"QQBot {token}",
                "X-Union-Appid": self._config.app_id,
            }
            if body is not None:
                headers["Content-Type"] = "application/json"
            response = await client.request(method, url, json=body, headers=headers, follow_redirects=False)
        except (httpx.ConnectError, httpx.ConnectTimeout) as exc:
            # 连接都没建立 → 确定没送到，可以重试
            raise ChannelError(
                ChannelErrorKind.unreachable,
                f"QQ API 不可达: {type(exc).__name__}",
                retriable=True,
            ) from exc
        except httpx.HTTPError as exc:
            # 读超时这类：请求可能已经到达平台并被执行 → 结果未知，不能重发
            raise ChannelError(
                ChannelErrorKind.uncertain,
                f"QQ API 请求结果未知（{type(exc).__name__}），需对账而非重发",
            ) from exc
        finally:
            if owns:
                await client.aclose()

        if response.status_code == 401 and allow_retry:
            # 提前刷新也会撞上平台侧作废（改密钥、切沙箱/正式）。
            # 401 = 未被受理，所以重试是安全的。
            logger.warning("QQ API 返回 401，强制刷新 token 后重试一次")
            self._token = None
            self._token_expires_at = 0.0
            return await self._request_with_retry(method, path, body, allow_retry=False, with_status=with_status)
        if response.status_code == 401:
            self.last_error = "unauthorized"
            raise ChannelError(
                ChannelErrorKind.unauthorized,
                f"QQ 鉴权失败（401）：{_body_snippet(response)}",
            )
        if response.status_code == 403:
            raise ChannelError(
                ChannelErrorKind.unauthorized,
                f"QQ 拒绝访问（403），通常是机器人缺少对应权限: {_body_snippet(response)}",
            )
        if response.status_code == 429:
            raise ChannelError(
                ChannelErrorKind.rate_limited,
                f"QQ 限流: {_body_snippet(response)}",
                retriable=True,
            )
        if response.status_code >= 500:
            # 5xx：平台可能已经发出去也可能没有 → 结果未知，**不能重发**
            raise ChannelError(
                ChannelErrorKind.uncertain,
                f"QQ 服务端 {response.status_code}，投递结果未知: {_body_snippet(response)}",
            )
        if 300 <= response.status_code < 400:
            raise ChannelError(ChannelErrorKind.uncertain, "QQ 接口重定向，未取得目标回执")
        if response.status_code >= 400:
            raise ChannelError(
                ChannelErrorKind.rejected,
                f"QQ 拒绝发送 HTTP {response.status_code}: {_body_snippet(response)}",
            )
        if response.status_code not in (200, 201, 204):
            raise ChannelError(ChannelErrorKind.uncertain, "QQ 尚未给出该操作的确定回执")
        if not response.content:
            return (response.status_code,{}) if with_status else {}
        try:
            data = response.json()
        except ValueError as exc:
            raise ChannelError(
                ChannelErrorKind.uncertain, "QQ 响应不是 JSON，投递结果未知"
            ) from exc

        # 官方 v2 用 `err_code` 表达业务失败，**HTTP 状态可能仍是 200**。
        # 不认这个字段的话，一次失败的发送会被当成成功（而它没有 id，
        # 只会退化成 uncertain——分类不准，运维排查时看不到真正原因）。
        if isinstance(data, dict):
            err_code = next((data.get(k) for k in ("err_code", "code") if data.get(k) not in (None, 0, "0")), None)
            if err_code not in (None, 0, "0"):
                raise ChannelError(
                    ChannelErrorKind.rejected,
                    f"QQ 接口返回业务错误: {_body_snippet(response)}",
                )
        return (response.status_code,data) if with_status else data

    # ---------------------------------------------------- 被动回复窗口

    def pending_reply(self, envelope: InteractionEnvelope) -> dict | None:
        """Carry the original passive window across a pending turn, never a newer inbound."""
        ref = envelope.window_ref
        current = self._passive.get(ref)
        if not current or envelope.connector_instance != self.instance_id:
            return None
        guild = ref if target(ref, self.instance_id).surface.startswith("guild_") else None
        if self._event_key(current.msg_id, guild) != envelope.external_event_id:
            return None
        ttl, count = self.config.passive_quota(is_group=current.is_group)
        age = self._now() - current.opened_at
        if not 0 <= age <= ttl or current.used >= count:
            return None
        opened = datetime.now(UTC).timestamp() - age
        if envelope.received_at and envelope.received_at.tzinfo:
            opened = min(opened, envelope.received_at.timestamp())
        return {
            "ref": ref, "account": self.configured_account_id, "instance": self.instance_id,
            "msg": current.msg_id, "group": current.is_group, "opened": opened, "used": current.used,
            "expires": opened + ttl, "maximum": count,
        }

    def push_only(self) -> QQBotConnector:
        """A queued push must use the recipient's live grant, never a newer inbound."""
        scoped = copy(self)
        scoped._passive = {}
        return scoped

    def resume_reply(self, ref: str, group: bool, saved: dict) -> tuple[QQBotConnector, str] | None:
        """Scope this copy to one verified reply. Never replace a live connector's latest window."""
        if (saved.get("ref") != ref or saved.get("group") is not group
                or saved.get("instance") != self.instance_id or saved.get("account") != self.configured_account_id):
            return None
        ttl, count = self.config.passive_quota(is_group=group)
        age = datetime.now(UTC).timestamp() - saved["opened"]
        if not 0 <= age <= min(ttl, saved["expires"] - saved["opened"]):
            return None
        used = saved["used"]
        current = self._passive.get(ref)
        if current and current.msg_id == saved["msg"]:
            used = max(current.used, used)
        if not 0 <= used < min(count, saved["maximum"]):
            return None
        scoped = copy(self)
        suffix = "group" if group else "private"
        scoped._config = replace(self.config, **{
            f"passive_max_replies_{suffix}": min(count, saved["maximum"]),
            f"passive_window_seconds_{suffix}": min(ttl, saved["expires"] - saved["opened"]),
        })
        scoped._passive = {ref: _PassiveWindow(saved["msg"], self._now() - age, used, group)}
        return scoped, saved["msg"]

    async def _claim_passive(
        self, ref: str, reply_to: str | None, reserve: Callable[[str], Awaitable[bool]] | None,
    ) -> tuple[str, int] | None:
        """Disjoint sequence numbers for the API and a worker resuming the same inbound."""
        while taken := self._take_passive(ref, reply_to):
            if not reserve:
                return taken
            mid, seq = taken
            label = json.dumps([self.configured_account_id, self.instance_id, ref, mid, seq])
            if await reserve(hashlib.sha256(label.encode()).hexdigest()):
                return taken
            reply_to = mid
        return None

    def can_reply_private(self, window_ref: str) -> bool:
        """只读检查本私聊尚未用完的被动回复凭据，发送时再实际扣减。"""
        window = self._passive.get(window_ref)
        if not window or window.is_group or not window_ref.startswith(f"{self.instance_id}:private:"):
            return False
        ttl, maximum = self._config.passive_quota(is_group=False)
        return 0 <= self._now() - window.opened_at <= ttl and window.used < maximum

    def remaining_private_replies(self, window_ref: str) -> int | None:
        """可用被动回复次数只影响排版，发送时仍核对原消息和实际额度。"""
        if not self.can_reply_private(window_ref):
            return None
        _, maximum = self._config.passive_quota(is_group=False)
        return maximum - self._passive[window_ref].used

    def remaining_group_replies(self, window_ref: str) -> int | None:
        """Number of replies remaining in the current group window, if known."""
        window = self._passive.get(window_ref)
        if self._config.supports_proactive or window is None or not window.is_group:
            return None
        ttl, maximum = self._config.passive_quota(is_group=True)
        if self._now() - window.opened_at > ttl:
            return None
        return max(0, maximum - window.used)

    def _reply_problem(self, message: OutboundMessage, kind: ChannelErrorKind) -> ChannelError:
        window = self._passive.get(message.window_ref)
        if window and (not message.reply_to or window.msg_id == message.reply_to):
            ttl, maximum = self._config.passive_quota(is_group=window.is_group)
            if self._now() - window.opened_at > ttl:
                return ChannelError(kind, "QQ 回复时限已过，请等待对方再次发来消息", reason="reply_expired")
            if window.used >= maximum:
                return ChannelError(kind, "QQ 回复次数已用尽，请等待对方再次发来消息", reason="reply_exhausted")
        missing = "未找到本次回复对应的原消息" if message.reply_to else "没有可回复的原消息"
        if kind is ChannelErrorKind.unsupported:
            missing += "，当前实例未启用主动推送"
        return ChannelError(kind, missing, reason="reply_missing")

    def _take_passive(
        self, window_ref: str, reply_to: str | None
    ) -> tuple[str, int] | None:
        """取这次发送可用的 (msg_id, msg_seq)；没有可用窗口就返回 None。

        - 显式给了 ``reply_to``：以它为准（可能是更早的消息）
        - 否则用该窗口最近一条入站消息开启的窗口
        - 过期 / 次数用尽 → None（上层据此判定为主动推送）
        """
        msg_id = reply_to or None
        if msg_id is None:
            window = self._passive.get(window_ref)
            if window is None:
                return None
            msg_id = window.msg_id
        window = self._passive.get(window_ref)
        if window is not None and window.msg_id == msg_id:
            ttl, max_replies = self._config.passive_quota(is_group=window.is_group)
            age = self._now() - window.opened_at
            if age > ttl:
                logger.info(
                    "被动回复窗口已过期（%.0fs > %.0fs，%s），按主动推送处理",
                    age,
                    ttl,
                    "群聊" if window.is_group else "单聊",
                )
                return None
            if window.used >= max_replies:
                logger.info(
                    "被动回复次数用尽（%d/%d，%s），按主动推送处理",
                    window.used,
                    max_replies,
                    "群聊" if window.is_group else "单聊",
                )
                return None
            seq = window.used + 1
            self._passive[window_ref] = _PassiveWindow(
                msg_id=msg_id,
                opened_at=window.opened_at,
                used=seq,
                is_group=window.is_group,
            )
            return msg_id, seq
        raise ChannelError(ChannelErrorKind.rejected, "回复锚不属于本目标的当前窗口")

    def _remember_passive(
        self, window_ref: str, msg_id: str, *, is_group: bool
    ) -> None:
        """记下一条入站消息开启的被动回复窗口。"""
        key = (window_ref, msg_id)
        if key in self._recent_windows:
            return  # Signed Webhook retry / duplicate @ and full event must not renew quota or TTL.
        self._recent_windows[key] = None
        if len(self._recent_windows) > 8192:
            self._recent_windows.popitem(last=False)
        self._prune_passive()
        self._passive[window_ref] = _PassiveWindow(
            msg_id=msg_id, opened_at=self._now(), used=0, is_group=is_group
        )

    def _prune_passive(self) -> None:
        """清掉过期窗口，避免长期运行时无限增长。"""
        now = self._now()
        # 用两种场景里更长的那个做清理阈值，短的由取用时按窗口自己的场景判断
        ttl = max(
            self._config.passive_window_seconds_private,
            self._config.passive_window_seconds_group,
            1.0,
        )
        expired = [key for key, win in self._passive.items() if now - win.opened_at > ttl]
        for key in expired:
            self._passive.pop(key, None)

    # ------------------------------------------------------------ 入站

    async def verify_inbound(self, headers: dict[str, str], body: bytes) -> bool:
        """校验 Webhook 签名（Ed25519，签名内容 ``timestamp + body``）。

        **没有密钥就一律返回 False**：无法验签等于无法确认来源，
        宽松通过会把"谁都能伪造用户消息"变成默认行为。
        """
        normalized = {k.lower(): v for k, v in headers.items()}
        signature = normalized.get("x-signature-ed25519")
        timestamp = normalized.get("x-signature-timestamp")
        public_key = self._public_key()
        if public_key is None:
            logger.warning(
                "QQ 机器人没有配置 bot_secret / webhook 公钥，拒绝一切入站事件"
            )
            return False
        if not signature or not timestamp:
            return False
        try:
            ts = int(timestamp)
        except (TypeError, ValueError):
            return False
        if abs(time.time() - ts) > _REPLAY_WINDOW_SECONDS:
            return False
        message = str(timestamp).encode() + body
        try:
            public_key.verify(bytes.fromhex(signature), message)
            return True
        except Exception:  # noqa: BLE001 - 签名不匹配/格式错都是拒绝
            return False

    def normalize_inbound(self, payload: dict) -> InteractionEnvelope:
        """把事件体翻译成交互信封，并记下被动回复窗口。

        **身份不在这里解析**：``account_ref`` 只是渠道侧 openid，
        服务器再按 (instance, openid) 查绑定表。
        """
        guild = guild_message(payload, self.config.official_scopes, self.instance_id)
        if guild:
            guild_ref, author, mid = guild
            data = payload["d"]
            self._remember_passive(guild_ref, mid, is_group=payload["t"] != "DIRECT_MESSAGE_CREATE")
            return InteractionEnvelope(connector_instance=self.instance_id, external_event_id=self._event_key(mid, guild_ref),
                receiver_account_ref=self.configured_account_id, account_ref=author, window_ref=guild_ref,
                received_at=datetime.now(UTC), modality=Modality.text,
                parts=[InputPart(modality=Modality.text, text=str(data.get("content") or ""))],
                mentions_actor=payload["t"] == "AT_MESSAGE_CREATE")
        parsed = parse_inbound_event(
            payload, accept_full_group=self._config.accept_full_group and self._config.supports_group
        )
        if parsed.is_group and not self._config.supports_group:
            raise ChannelError(ChannelErrorKind.unsupported, "此 QQ 实例未启用群聊")
        # parse_inbound_event 已经保证群消息带 group_openid、私聊带 openid，
        # 这里的 or "" 只是让类型收敛；真为空会在下面 envelope 校验里暴露。
        target_id = (parsed.group_openid or "") if parsed.is_group else parsed.account_ref
        window_ref = window_ref_for(
            instance_id=self.instance_id,
            is_group=parsed.is_group,
            target_id=target_id,
        )
        # 这条消息就是后续被动回复能用的"凭据"。不记下来的话，
        # 回复时就没法带 msg_id，只能当成主动推送（默认被拒）。
        self._remember_passive(
            window_ref, parsed.message_id, is_group=parsed.is_group
        )

        parts = [InputPart(modality=Modality.text, text=parsed.text)]
        media_refs = list(parsed.media_refs)
        if media_refs:
            # 与 OneBot 侧一致的占位标记：让模型知道"这里有个附件"，
            # 同时 bridge 会剥掉标记判断"有没有真话"。
            markers = []
            allowed_refs = set(media_refs)
            for attachment in (payload.get("d") or {}).get("attachments") or []:
                if not isinstance(attachment, dict):
                    continue
                ref = attachment.get("url")
                if not isinstance(ref, str) or ref not in allowed_refs:
                    continue
                declared = attachment.get("content_type")
                mime = declared.split(";", 1)[0].strip().lower() if isinstance(declared, str) else ""
                # 官方的语音枚举是 voice，CDN 下载路径常常完全没有扩展名。
                marker = media_marker(mime or _guess_content_type(ref))
                markers.append(marker)
                modality = {"[voice]": Modality.audio, "[image]": Modality.image,
                            "[video]": Modality.video}.get(marker)
                if modality is not None:
                    # voice 是分类而非编码，不凭此假定 SILK 或 WAV。
                    parts.append(InputPart(modality=modality, media_ref=ref, mime_type=mime if "/" in mime else None))
            parts[0] = InputPart(modality=Modality.text, text=f"{parsed.text}{''.join(markers)}")

        # In full-group events the parser removes all inline mentions. Keep the
        # targeting evidence separate from the platform's explicit is_you flag.
        mentions_people = None
        reply_to = None
        if parsed.event_type == EVENT_GROUP_MESSAGE_CREATE:
            data = payload["d"]
            mentions = data.get("mentions")
            content = data.get("content")
            mentions_people = bool(isinstance(mentions, list) and mentions) or (
                isinstance(content, str) and strip_mentions(content)[1]
            )
            reference = data.get("message_reference")
            if isinstance(reference, dict):
                target = reference.get("message_id")
                if isinstance(target, str) and 0 < len(target) <= 128:
                    reply_to = target

        return InteractionEnvelope(
            connector_instance=self.instance_id,
            # 去重键：消息 id 在同一机器人下唯一；带上 app_id 让多机器人共库时
            # 也不会互相覆盖。
            external_event_id=self._event_key(parsed.message_id),
            receiver_account_ref=self.configured_account_id or None,
            account_ref=parsed.account_ref,
            sender_name=parsed.display_name,
            window_ref=window_ref,
            occurred_at=parsed.occurred_at,
            received_at=datetime.now(UTC),
            modality=parsed.modality(),
            parts=parts,
            media_refs=media_refs,
            mentions_actor=parsed.mentions_actor,
            platform_mentions_people=mentions_people,
            reply_to=reply_to,
        )

    def _event_key(self, mid: str, guild_ref: str | None = None) -> str:
        key = f"{self.configured_account_id}:{guild_ref}:{mid}" if guild_ref else f"{self.configured_account_id}:{mid}"
        if len(key)>128:
            key="qoe_" + hashlib.sha256(key.encode()).hexdigest()
            self._event_native[key]=mid
            if len(self._event_native)>8192:
                self._event_native.popitem(last=False)
        return key

    def platform_message_id_for_event(self, event_id: str) -> str | None:
        if event_id.startswith("qoe_"):
            return self._event_native.get(event_id)
        prefix = self.configured_account_id + ":"
        if not event_id.startswith(prefix):
            return None
        mid = event_id.rsplit(":", 1)[-1]
        return mid if NATIVE.fullmatch(mid) else None

    async def whole_group_history(self, window_ref: str) -> frozenset[str] | GroupHistoryAssertion | None:
        from connectors.group_history import whole_group_history

        return await whole_group_history(self, window_ref)

    @property
    def configured_account_id(self) -> str:
        return self._config.app_id.strip()

    async def fetch_media(self, media_ref: str) -> tuple[bytes, str]:
        """仅从已知的腾讯附件 CDN 流式读取；不转发 API 客户端凭据、不跟随跳转。"""
        from urllib.parse import urlparse

        from connectors.media_url import host_allowed, port_is_standard

        try:
            parsed = urlparse(media_ref)
            approved = (
                parsed.scheme == "https"
                and parsed.username is None
                and parsed.password is None
                and host_allowed(parsed.hostname or "", {"multimedia.nt.qq.com.cn", "qpic.cn"})
                and port_is_standard(parsed)
                and "\\" not in media_ref
                and not any(ord(ch) < 32 for ch in media_ref)
            )
        except ValueError:
            approved = False
        if not approved:
            raise ChannelError(ChannelErrorKind.rejected, "QQ 附件仅允许已验证的 HTTPS 媒体域名和标准端口")
        limit = self._config.media_download_max_bytes
        client, owns = self._client()
        try:
            # 独立 Request 不继承 client 默认的 Authorization 或 Cookie。
            response = await client.send(
                httpx.Request("GET", media_ref, headers={"Accept-Encoding": "identity"}),
                auth=None, follow_redirects=False, stream=True,
            )
            try:
                if response.status_code != 200:
                    raise ChannelError(ChannelErrorKind.rejected, f"附件下载 HTTP {response.status_code}")
                if response.headers.get("content-encoding", "identity").lower() != "identity":
                    raise ChannelError(ChannelErrorKind.rejected, "QQ 附件不接受额外的传输压缩")
                declared = response.headers.get("content-length", "")
                if declared.isascii() and declared.isdecimal() and (len(declared) > 12 or int(declared) > limit):
                    raise ChannelError(ChannelErrorKind.rejected, "QQ 附件超过下载上限")
                data = bytearray()
                async for chunk in response.aiter_bytes():
                    if len(data) + len(chunk) > limit:
                        raise ChannelError(ChannelErrorKind.rejected, "QQ 附件超过下载上限")
                    data.extend(chunk)
                return bytes(data), response.headers.get("content-type", "application/octet-stream")
            finally:
                await response.aclose()
        except httpx.HTTPError as exc:
            raise ChannelError(ChannelErrorKind.unreachable, f"附件下载失败: {type(exc).__name__}", retriable=True) from exc
        finally:
            if owns:
                await client.aclose()

    def render_output(self, text: str, *, modalities: list[Modality]) -> list[str]:
        """按单条上限分片（中文句末标点优先），不截断、不丢字。"""
        return split_text(text, self._config.max_text_length)

    # ------------------------------------------------------------ 对账 / 能力

    async def query_receipt(self, query: ReceiptQuery) -> DeliveryReceipt:
        """对账：QQ 官方**没有**按消息 id 查投递状态的公开接口。

        所以这里只能返回 ``uncertain`` 并说明原因——把它报成 delivered
        等于凭空造一个"送达"结论；报成 failed 又会导致重复发送。
        """
        return DeliveryReceipt(
            receipt_id=new_id("rcpt"),
            operation_id=query.operation_id,
            channel=self.connector_id,
            state=DeliveryState.uncertain,
            platform_message_id=query.platform_message_id,
            observed_at=datetime.now(UTC),
            detail=(
                "QQ 官方不提供逐条投递状态查询；只能确认平台已受理（未核实是否存在"
                "其它查询途径），需人工核对"
            ),
        )

    def supports_recall_in(self, *, is_group: bool) -> bool:
        """私聊只允许尝试撤回本人同窗消息，群聊沿用单独的明确授权。"""
        if is_group:
            return self._config.own_group_recall and self._config.supports_group
        scopes = self._config.official_scopes
        return "c2c_recall" in scopes or (not scopes and not self._config.official_scopes_explicit)

    def can_recall_send(self, window_ref: str, platform_message_id: str, *, is_group: bool) -> bool:
        """仅查询同一窗口的本人回执。真正撤回时仍须再次核对并认领。"""
        if not self.supports_recall_in(is_group=is_group):
            return False
        if not window_ref.startswith(f"{self.instance_id}:{'group' if is_group else 'private'}:"):
            return False
        sent = self._own_group_sends.get((window_ref, platform_message_id))
        return sent is not None and 0 <= self._now() - sent < _RECALL_SECONDS

    def can_recall_group_send(self, window_ref: str, platform_message_id: str) -> bool:
        return self.can_recall_send(window_ref, platform_message_id, is_group=True)

    async def recall(self, request: RecallRequest) -> RecallReceipt:
        """只认本进程、本账号在指定会话近期发出的原生回执。"""
        mid = request.platform_message_id

        def result(state: OutboundRecallState, detail: str) -> RecallReceipt:
            return RecallReceipt(
                receipt_id=new_id("rcpt"), channel=self.connector_id, state=state,
                platform_message_id=mid if NATIVE.fullmatch(mid) else None,
                observed_at=datetime.now(UTC), detail=detail,
            )

        if not self.supports_recall_in(is_group=request.is_group):
            return result(OutboundRecallState.unsupported, "当前 QQ 会话未开放本人消息撤回")
        schedule = request.window_ref.split(":")
        if (
            len(schedule) != 3 or schedule[0] != self.instance_id or schedule[1] != ("group" if request.is_group else "private")
            or not _QQ_SEGMENT.fullmatch(schedule[2]) or not NATIVE.fullmatch(mid)
        ):
            return result(OutboundRecallState.unsupported, "撤回必须使用本实例有效的会话和平台消息 ID")
        key = (request.window_ref, mid)
        sent_after = self._own_group_sends.get(key)
        if sent_after is None:
            return result(OutboundRecallState.unsupported, "没有本进程向此会话成功发送的记录，未调用撤回")
        if sent_after == float("-inf"):
            return result(OutboundRecallState.uncertain, "该回执已有撤回请求，不会重发")
        if not 0 <= self._now() - sent_after < _RECALL_SECONDS:
            return result(OutboundRecallState.expired, "已超过 QQ 官方撤回的两分钟窗口")

        try:
            token = await self.access_token()
        except ChannelError:
            return result(OutboundRecallState.uncertain, "暂时无法取得 QQ 访问凭据，未调用撤回")
        # Token fetching or another task may have crossed the deadline or consumed this exact receipt.
        if not 0 <= self._now() - sent_after < _RECALL_SECONDS:
            return result(OutboundRecallState.expired, "已超过 QQ 官方撤回的两分钟窗口")
        if not getattr(self, "_ling_runtime_active", True) or not self.supports_recall_in(is_group=request.is_group):
            return result(OutboundRecallState.unsupported, "账号或撤回权限已变更，未调用撤回")
        if self._own_group_sends.get(key) != sent_after:
            return result(OutboundRecallState.uncertain, "该回执已有撤回请求，不会重发")
        # Mark as consumed before the first network await. Unknown results must never be retried blindly.
        self._own_group_sends[key] = float("-inf")
        path = send_path(is_group=request.is_group, target_id=schedule[2]) + "/" + mid
        client, owns = self._client()
        try:
            response = await client.delete(
                f"{self._config.base_url}{path}", follow_redirects=False,
                headers={"Authorization": f"QQBot {token}", "X-Union-Appid": self._config.app_id},
            )
        except httpx.HTTPError:
            return result(OutboundRecallState.uncertain, "未取得可靠的 QQ 官方撤回回执")
        finally:
            if owns:
                await client.aclose()
        if response.status_code == 200 and not response.content:
            # 官方接口明确约定 HTTP 200 空响应体成功；不能把任意 2xx 或 JSON 当作成功。
            return result(OutboundRecallState.recalled, "QQ 官方平台已确认撤回")
        try:
            outcome = response.json()
        except ValueError:
            outcome = {}
        code = str(outcome.get("err_code") or outcome.get("code") or "") if isinstance(outcome, dict) else ""
        if code == "40064004":
            return result(OutboundRecallState.expired, "QQ 官方拒绝：消息已过撤回期限")
        if code in {"40064009", "40064010"} or response.status_code == 404:
            return result(OutboundRecallState.not_found, "平台上已找不到该消息，未确认本次撤回成功")
        if code == "40062003" or response.status_code in {401, 403, 429}:
            return result(OutboundRecallState.unsupported, "QQ 官方暂未授权或拒绝本次撤回")
        return result(OutboundRecallState.uncertain, "未取得符合官方约定的撤回回执")

    def capabilities(self) -> CapabilityDescriptor:
        """能力声明。

        - ``enabled``：凭据齐备且开关打开（**不代表**凭据有效，有效性只能探）
        - ``supports_proactive``：默认 False。主动推送要平台单独授权，
          这里如实反映配置，不把"想发"当成"能发"。
        """
        return CapabilityDescriptor(
            capability_id="qqbot.message",
            version="v2",
            modalities=[Modality.text],
            supports_private=True,
            supports_group=self._config.supports_group,
            supports_proactive=self._config.supports_proactive,
            # 官方接口不支持编辑已发消息
            supports_edit=False,
            # 这里只表示至少一个会话类型可用，候选及执行还要按实际会话核对。
            supports_recall=self.supports_recall_in(is_group=False) or self.supports_recall_in(is_group=True),
            # QQ 官方接口没有拍一拍。显式写 False 而不是靠字段默认值：默认值将来若被
            # 改动，这里不会跟着变——**能力声明要写在知道实情的地方**。
            supports_poke=False,
            supports_media=self._config.supports_media and self._config.configured,
            supported_media=(
                [Modality.image, Modality.audio] + ([Modality.video] if "rich_video" in self.config.official_scopes else []) if self._config.supports_media and self._config.configured else []
            ),
            max_text_length=self._config.max_text_length,
            receipt_reliability="best_effort",
            enabled=self._config.configured,
        )

    async def health(self) -> tuple[bool, str]:
        """探活：能不能换到 token。

        只能证明**鉴权**通过；消息能否真的发出去取决于被动窗口/主动权限，
        这一点在返回里如实写出来，不冒充"已连通"。

        ``app_id`` **只出指纹**：这条 detail 会原样进 HTTP 响应（历史上还
        没有鉴权），把 app_id 明文写进去等于把机器人身份对外公布。要核对
        "是不是用错凭据"，指纹（sha256 前 8 位）就够了。
        """
        if not self._config.configured:
            return False, "缺少 app_id / client_secret（未配置凭据）"
        try:
            await self.access_token()
        except ChannelError as exc:
            return False, f"{exc.kind.value}: {exc.message}"
        remaining = max(0.0, self._token_expires_at - self._now())
        return True, (
            f"鉴权通过（app_id 指纹 {_hash_for_log(self._config.app_id)}，"
            f"token 剩余 {remaining:.0f}s，"
            f"环境={'沙箱' if self._config.sandbox else '正式'}）；"
            "消息收发权限未验证"
        )

    # ------------------------------------------------------------ 签名工具

    def _public_key(self):  # noqa: ANN202
        """取用于验签的 Ed25519 公钥；没有可用的密钥就返回 None。"""
        from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PublicKey

        if self._config.webhook_public_key_hex:
            try:
                return Ed25519PublicKey.from_public_bytes(
                    bytes.fromhex(self._config.webhook_public_key_hex)
                )
            except (ValueError, TypeError):
                logger.warning("LING_QQBOT_WEBHOOK_PUBLIC_KEY 不是合法 hex 公钥，忽略")
        if self._config.bot_secret:
            return _private_key_from_secret(self._config.bot_secret).public_key()
        return None

    def sign_url_validation(self, plain_token: str, event_ts: str) -> dict[str, str]:
        """回调地址校验（op=13）要回的东西。

        官方要求返回 ``{"plain_token": ..., "signature": hex(ed25519(event_ts + plain_token))}``，
        私钥由 BotSecret 派生（**未核实**派生的补齐规则）。
        """
        if not self._config.bot_secret:
            raise ChannelError(
                ChannelErrorKind.unauthorized,
                "没有配置 bot_secret，无法完成回调地址校验",
            )
        signature = _private_key_from_secret(self._config.bot_secret).sign(
            (event_ts + plain_token).encode()
        )
        return {"plain_token": plain_token, "signature": signature.hex()}


# ------------------------------------------------------------------ 工具


def ed25519_seed(bot_secret: str) -> bytes:
    """BotSecret → Ed25519 seed（32 字节）。

    **未核实**：官方文档没有明说短 secret 的补齐方式。此处用"循环重复后截断
    到 32 字节"——这是同类实现里常见的做法。若平台侧计算方式不同，
    表现为"所有回调验签都失败"，此时直接配 ``webhook_public_key_hex`` 绕过。
    """
    raw = (bot_secret or "").encode("utf-8")
    if not raw:
        return b""
    repeats = 32 // len(raw) + 1
    return (raw * repeats)[:32]


def _private_key_from_secret(bot_secret: str):  # noqa: ANN202
    from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey

    seed = ed25519_seed(bot_secret)
    if not seed:
        raise ChannelError(ChannelErrorKind.unauthorized, "bot_secret 为空，无法派生签名密钥")
    return Ed25519PrivateKey.from_private_bytes(seed)


def _guess_content_type(url: str) -> str:
    """从附件 url 猜类型，仅用于正文占位标记。猜不出按 file。"""
    lowered = url.lower().split("?", 1)[0]
    for kind in ("image", "voice", "video"):
        if kind in lowered:
            return kind
    for ext, kind in (
        (".png", "image"),
        (".jpg", "image"),
        (".jpeg", "image"),
        (".gif", "image"),
        (".mp3", "voice"),
        (".silk", "voice"),
        (".mp4", "video"),
    ):
        if lowered.endswith(ext):
            return kind
    return "file"


def _body_snippet(response: httpx.Response, limit: int = 200) -> str:
    """错误体摘要。用摘要而不是全量：错误体可能很长，也可能含不该进日志的字段。"""
    try:
        data = response.json()
        code = (data.get("err_code") or data.get("code")) if isinstance(data, dict) else None
        return ("code="+str(code)) if code is not None and str(code).isdigit() and len(str(code))<=12 else f"<{response.status_code}>"
    except Exception:  # noqa: BLE001 - 读不到正文不该掩盖原始错误
        return f"<{response.status_code}>"


def _hash_for_log(value: str) -> str:
    """配置自检时打印指纹而不是明文（用于排查"用错凭据"）。"""
    return hashlib.sha256(value.encode()).hexdigest()[:8]


def describe_config(config: QQBotConfig) -> dict[str, Any]:
    """配置摘要（不含明文密钥），给 /health 与管理端展示用。

    **``app_id`` 只给指纹**：它原来是明文放进来的，于是任何能拿到这个摘要
    的人（历史上 ``/v1/qqbot/health`` 还没有鉴权）都知道了机器人的 AppID。
    AppID 不是密钥，但它是机器人身份的一半，配合泄露的 secret 就是完整的
    凭据；而排查"是不是配错了 app_id"用指纹就够。要明文请从环境变量读。
    """
    return {
        "instance_id": config.instance_id,
        "app_id_fingerprint": _hash_for_log(config.app_id) if config.app_id else "",
        "app_id_configured": bool(config.app_id),
        "sandbox": config.sandbox,
        "base_url": config.base_url,
        "bot_secret_configured": bool(config.bot_secret),
        "supports_proactive": config.supports_proactive,
        "supports_media": config.supports_media,
        "max_text_length": config.max_text_length,
    }


__all__ = ["QQBotConnector", "describe_config", "ed25519_seed"]
