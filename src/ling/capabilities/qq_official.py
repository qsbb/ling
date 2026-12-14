"""QQ official App capabilities. This is deliberately not a OneBot API proxy.

Paths, identities, role checks, receipt meaning and the verified event used as
authority are owned by the adapter; tool args never choose the account or peer.
"""

from __future__ import annotations

import base64
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from typing import Any
from urllib.parse import urlsplit

from connectors.qqbot import evidence, guild_business
from connectors.qqbot.guild_catalog import GUILD, SCHEMAS
from connectors.qqbot.surfaces import NATIVE, Target, target

from ling.capabilities.qq_state import ScopeError
from ling.capabilities.tools import ToolRisk, ToolSpec
from ling.contracts.v1 import AttachmentKind, OutboundAttachment
from ling.infra.security import SecretBox
from ling.ports.channel import ChannelError, ChannelErrorKind, OutboundMessage

V = "official-v2.2026-12"
BR = frozenset({"private", "group"})
G = frozenset({"group"})
C = frozenset({"private"})
CH = frozenset({"guild_channel"})
DM = frozenset({"guild_dm"})
ALL = BR | CH | DM


@dataclass(frozen=True)
class Contract:
    name: str
    label: str
    surfaces: frozenset[str]
    scope: str
    effect: str
    fields: tuple[str, ...]
    proof: str
    route: str = "qq_official"


def op(
    name: str,
    label: str,
    surfaces: frozenset[str],
    scope: str = "",
    effect: str = "read_only",
    fields: tuple[str, ...] = (),
    proof: str = "当前对象的原生观察",
    route: str = "qq_official",
) -> Contract:
    return Contract(name, label, surfaces, scope, effect, fields, proof, route)


OPS = [
    op("objects", "查看本窗口可用的已验证事件/附件句柄", ALL),
    op("c2c_reply", "回复原 C2C 消息", C, "", "external_write", ("text",), "原生消息 ID"),
    op("group_reply", "在原群回复", G, "", "external_write", ("text",), "原生消息 ID"),
    op(
        "push",
        "按当前受众的已验证推送资格主动发消息",
        BR,
        "",
        "external_write",
        ("text",),
        "主动消息 ID，不冒充被动回复",
    ),
    op(
        "event_reply",
        "回复本窗口签名事件",
        BR,
        "",
        "external_write",
        ("handle", "text"),
        "原 event_id 的平台消息 ID",
    ),
    op("group_info", "读取当前群资料", G, "group_admin"),
    op("group_bot_state", "读取本 App 在当前群的角色和推送设置", G, "group_admin"),
    op(
        "group_review",
        "处理原入群申请，不等于本机器人主动申请",
        G,
        "group_admin",
        "destructive",
        ("handle", "decision"),
        "官方审批受理，不等于成员已加入",
    ),
    op(
        "group_mute",
        "设置或解除已观察成员的群禁言",
        G,
        "group_admin",
        "destructive",
        ("handle", "minutes"),
        "当前群管理员接口受理",
    ),
    op(
        "group_remove",
        "移除原群已观察成员（需内邀）",
        G,
        "group_remove_invited",
        "destructive",
        ("handle",),
        "官方移除回执",
    ),
    op(
        "guild_reply",
        "回复原子频道消息",
        CH,
        "guild_channel",
        "external_write",
        ("text",),
        "原子频道消息 ID",
    ),
    op(
        "guild_dm_reply",
        "回复原频道私信",
        DM,
        "guild_dm",
        "external_write",
        ("text",),
        "原 DM session 消息 ID",
    ),
    op(
        "guild_react",
        "对本子频道已观察消息添加系统表情",
        CH,
        "guild_reactions",
        "external_write",
        ("handle", "emoji"),
        "表态接口受理，不是普通群表态",
    ),
    op(
        "guild_pin",
        "把已观察消息加入本子频道精华",
        CH,
        "guild_pins",
        "external_write",
        ("handle",),
        "精华列表包含本消息 ID",
    ),
    op(
        "guild_audio",
        "控制当前音频子频道的播放状态",
        CH,
        "guild_audio",
        "external_write",
        ("control",),
        "音频类频道已核实及原生控制回执",
    ),
    op(
        "button_ack",
        "响应原按钮/快捷菜单（不执行按钮中的业务文本）",
        BR,
        "interaction",
        "external_write",
        ("handle",),
        "仅表示交互 ACK",
    ),
    op(
        "typing",
        "向当前单聊显示输入中",
        C,
        "typing",
        "external_write",
        ("seconds",),
        "输入状态受理，不是消息送达",
    ),
    op(
        "markdown",
        "向当前窗口发送原生 Markdown",
        BR,
        "markdown",
        "external_write",
        ("text",),
        "消息 ID",
    ),
    op(
        "keyboard",
        "发送已开通的模板键盘",
        BR,
        "keyboard",
        "external_write",
        ("text", "template"),
        "原生消息 ID",
    ),
    op(
        "image_card",
        "发送原生图文卡片",
        BR,
        "image_card",
        "external_write",
        ("title", "text", "url", "picture"),
        "原生消息 ID",
    ),
    op(
        "media_send",
        "向当前窗口重发已授权的本窗口附件",
        BR,
        "",
        "external_write",
        ("handle",),
        "暂存 file_info 后发送，需原消息 ID",
    ),
    op(
        "recall_own",
        "撤回本 App 在当前目标的近期自发消息",
        BR,
        "",
        "destructive",
        ("message",),
        "自发回执及原目标撤回接口确认",
    ),
    op("profile", "查询当前 C2C 对象的名称及主动推送资格", C, "c2c_profile"),
    op("members", "查看当前群成员（按原分页）", G, "group_admin", fields=("cursor",)),
    op("member", "查看原群已观察成员的资料", G, "group_admin", fields=("handle",)),
    op("requests", "查看当前群待审批入群申请（按原分页）", G, "group_admin", fields=("cursor",)),
    op("mute_view", "查看当前群的禁言规则状态", G, "group_admin"),
    op(
        "blacklist",
        "查看当前群的黑名单（需内邀）",
        G,
        "group_blacklist_invited",
        fields=("cursor",),
    ),
    op(
        "blacklist_add",
        "把已观察成员加入当前群的黑名单（需内邀）",
        G,
        "group_blacklist_invited",
        "destructive",
        ("handle",),
        "官方答复无失败对象，不代表踢人",
    ),
    op(
        "blacklist_remove",
        "从原群黑名单移除已观察的对象（需内邀）",
        G,
        "group_blacklist_invited",
        "destructive",
        ("handle",),
        "官方答复无失败对象，不代表入群",
    ),
    op("subscription", "查看本窗口最近的模板订阅变动", C, "subscription"),
    op(
        "gateway",
        "令牌签发、验签、心跳与恢复",
        ALL,
        "",
        "service_only",
        (),
        "内部状态，不是角色动作",
        "service_only",
    ),
    op(
        "membership_apply",
        "按群号主动提交机器人入群申请",
        G,
        "",
        "unsupported",
        (),
        "没有已证官方 App 原生合同；不借个人账号",
        "platform_gap",
    ),
    op(
        "stream",
        "向当前 C2C 流式回复，末片独立验收",
        C,
        "stream",
        "external_write",
        ("opening", "text"),
        "首片与终片的同一流 ID",
    ),
    op(
        "custom_keyboard",
        "发送已开通内邀的原生交互按钮",
        BR,
        "custom_keyboard_invited",
        "external_write",
        ("text", "label", "button"),
        "原生键盘消息 ID，不代表按钮被点击",
    ),
    op(
        "multipart",
        "分片暂存并向原目标发送已授权的附件",
        BR,
        "multipart",
        "external_write",
        ("handle",),
        "逐片 PUT、确认、合并后消息 ID",
    ),
]
OPS.append(op("guild_events", "读取本频道/当前子频道已验证的事件类型", CH, "guild_events"))
OPS.append(
    op(
        "guild_dm_recall_own",
        "撤回本频道私信内本 App 发出的原消息（保留提示）",
        DM,
        "guild_recall",
        "external_write",
        ("message",),
        "原会话自己发送的原生 ID + HTTP 200",
    )
)
OPS.append(
    op(
        "guild_unreact",
        "移除本 App 对子频道原消息的表态",
        CH,
        "guild_reactions",
        "external_write",
        ("handle", "emoji"),
        "HTTP 204",
    )
)
OPS.append(
    op(
        "guild_reactors",
        "翻页查看原子频道消息指定表态的用户",
        CH,
        "guild_reactions",
        "read_only",
        ("handle", "emoji", "cursor"),
        "原生用户列表及分页状态",
    )
)
OPS.extend(
    op(
        name,
        spec.label,
        ALL if name == "share_link" else CH,
        spec.scope,
        "external_write" if spec.write else "read_only",
        spec.fields,
        "绑定频道对象的操作专属原生回执；论坛任务只记提交",
    )
    for name, spec in GUILD.items()
)
INDEX = {"qqbot_" + r.name: r for r in OPS}
S = {"type": "string", "minLength": 1, "maxLength": 1500}
FIELDS: dict[str, dict[str, Any]] = {
    **{k: S for k in ("text", "title", "url", "picture", "opening", "label")},
    "cursor": {
        "type": "string",
        "description": "first 或上页返回的原游标句柄",
        "pattern": "^(first|qr_[a-f0-9]{40})$",
    },
    "handle": {"type": "string", "pattern": "^qr_[a-f0-9]{40}$"},
    "message": {"type": "string", "pattern": "^[A-Za-z0-9_-][A-Za-z0-9_.=+-]{0,127}$"},
    "decision": {"type": "string", "enum": ["approve", "decline"]},
    "minutes": {"type": "integer", "minimum": 0, "maximum": 1440},
    "seconds": {"type": "integer", "minimum": 1, "maximum": 60},
    "emoji": {"type": "string", "pattern": "^[0-9]{1,8}$"},
    "control": {"type": "string", "enum": ["pause", "resume", "stop"]},
    **{k: {"type": "string", "pattern": "^[A-Za-z0-9_-]{1,128}$"} for k in ("template", "button")},
}
FIELDS.update(SCHEMAS)
BASE = "https://bot.q.qq.com/wiki/develop/api-v2/"
SOURCES = {
    "profile": "autogen/api/v2_users_user_openid_info.get.html",
    "members": "autogen/api/v2_groups_group_openid_members.get.html",
    "member": "autogen/api/v2_groups_group_openid_members_member_openid.get.html",
    "requests": "autogen/api/v2_groups_group_openid_join_request_list.get.html",
    "mute_view": "autogen/api/v2_groups_group_openid_restrict_chat_setting.get.html",
    "blacklist": "autogen/api/v2_groups_group_openid_member_blacklist.get.html",
    "blacklist_add": "autogen/api/v2_groups_group_openid_member_blacklist.post.html",
    "blacklist_remove": "autogen/api/v2_groups_group_openid_member_blacklist.post.html",
    "group_info": "autogen/api/v2_groups_group_openid_info.get.html",
    "group_bot_state": "autogen/api/v2_groups_group_openid_bot_state.get.html",
    "typing": "autogen/api/v2_users_user_openid_messages.post.html",
    "image_card": "autogen/api/v2_users_user_openid_messages.post.html",
    "subscription": "autogen/event/subscribe_message_status.html",
    "group_review": "autogen/api/v2_groups_group_openid_approval_join_request_member_openid.post.html",
    "group_mute": "autogen/api/v2_groups_group_openid_restrict_chat_setting.post.html",
    "group_remove": "autogen/api/v2_groups_group_openid_batch_remove_members.post.html",
    "guild_reply": "server-inter/channel/message/send.html",
    "guild_dm_reply": "server-inter/channel/message/dms.html",
    "guild_audio": "server-inter/channel/content/audio/audio_control.html",
    "guild_pin": "server-inter/channel/content/pins/put_pins_message.html",
    "guild_react": "server-inter/message/trans/emoji.html",
    "button_ack": "autogen/api/interactions_interaction_id.put.html",
    "media_send": "server-inter/message/rich-media.html",
    "multipart": "server-inter/message/rich-media.html",
    "stream": "autogen/api/v2_users_user_openid_stream_messages.post.html",
    "custom_keyboard": "server-inter/message/trans/msg-btn.html",
    "gateway": "dev-prepare/interface-framework/event-emit.html",
}


SOURCES["guild_unreact"] = SOURCES["guild_reactors"] = SOURCES["guild_react"]
SOURCES["guild_events"] = "autogen/event/channel_create.html"
SOURCES["guild_dm_recall_own"] = "server-inter/channel/message/dms.html"
SOURCES.update({name: spec.doc for name, spec in GUILD.items()})


def catalog() -> list[dict[str, Any]]:
    from connectors.qqbot.inventory import rows as inventory_rows

    return inventory_rows() + [
        dict(
            channel="qqbot",
            capability_id=f"qqbot.{r.name}",
            tool_id=k,
            grant_key=k,
            action=r.name,
            label=r.label,
            category="R" if r.effect == "read_only" else "D" if r.effect == "destructive" else "P",
            versions=[V],
            evidence=r.proof,
            model_callable=r.route == "qq_official",
            requires_confirmation=r.effect in {"external_write", "destructive"},
            effect=r.effect,
            route=r.route,
            surfaces=sorted(r.surfaces),
            qualification=r.scope,
            source=BASE + SOURCES.get(r.name, "server-inter/message/overview.html"),
            upstream_static=r.route != "platform_gap",
            live_verified=False,
        )
        for k, r in INDEX.items()
    ]


def _bound(window: Any, connector: Any) -> Target | None:
    if (
        not window
        or not connector
        or getattr(connector, "connector_id", "") != "qqbot"
        or window.channel != "qqbot"
        or not window.trusted_instance_key
        or window.trusted_instance_key[0] != "qqbot"
        or window.archived
        or getattr(window, "contact_unavailable", False)
        or not connector.config.configured
        or window.platform_account_ref != connector.configured_account_id
    ):
        return None
    try:
        t = target(window.connector_window_ref, connector.instance_id)
        shared = t.surface in {"group", "guild_channel"}
        if shared != (window.visibility == "group_scope"):
            return None
        return t
    except ChannelError:
        return None


def _eligible(r: Contract, t: Target, c: Any) -> bool:
    cfg = c.config
    return (
        r.route == "qq_official"
        and t.surface in r.surfaces
        and (not r.scope or r.scope in cfg.official_scopes)
        and (not t.surface.startswith("guild_") or t.surface in cfg.official_scopes)
        and (t.surface != "group" or cfg.supports_group)
        and (r.name != "push" or cfg.supports_proactive)
        and (r.name not in {"media_send", "multipart"} or cfg.supports_media)
        and (
            r.name not in {"group_remove", "blacklist", "blacklist_add", "blacklist_remove"}
            or "group_admin" in cfg.official_scopes
        )
        and (
            r.name != "recall_own"
            or c.supports_recall_in(is_group=t.surface == "group")
        )
    )


def specs(
    *, channel: str, grants: frozenset[str], window: Any, connector: Any
) -> tuple[ToolSpec, ...]:
    t = _bound(window, connector)
    if channel != "qqbot" or not t:
        return ()
    return tuple(
        ToolSpec(
            tool_id=k,
            version=V,
            description=r.label + "；" + r.proof,
            model_callable=True,
            risk=ToolRisk.read_only
            if r.effect == "read_only"
            else ToolRisk.irreversible
            if r.effect == "destructive"
            else ToolRisk.external_publish,
            requires_confirmation=r.effect != "read_only",
            reversible=False,
            idempotent=r.effect == "read_only",
            input_schema={
                "type": "object",
                "properties": {f: FIELDS[f] for f in r.fields},
                "required": list(r.fields),
                "additionalProperties": False,
            },
        )
        for k, r in INDEX.items()
        if k in grants and _eligible(r, t, connector)
    )


def out(status: str, proof: str, summary: str, **extra: Any) -> dict[str, Any]:
    return {"status": status, "evidence_type": proof, "safe_summary": summary, **extra}


def result_msg(data: Any) -> dict[str, Any]:
    mid = data.get("id") if isinstance(data, dict) else None
    if not isinstance(mid, str) or not NATIVE.fullmatch(mid):
        return out("unknown", "missing_native_message_id", "未取得原生消息号，不重发")
    return out(
        "succeeded", "platform_message_id", "QQ 平台已受理；不表示对方已读", evidence_ref=mid
    )


def empty_ack(data: Any, proof: str, summary: str) -> dict[str, Any]:
    if data != {}:
        return out("unknown", "unexpected_receipt", "接口回执与合同不符")
    return out("submitted", proof, summary)


async def observe_event(**kw: Any) -> dict[str, Any] | None:
    return await evidence.observe(**kw)


async def execute(
    *,
    connector: Any,
    window: Any,
    receiver: str,
    capability: str,
    args: dict[str, Any],
    operation_id: str,
    subject_id: str,
) -> dict[str, Any]:
    import re

    t = _bound(window, connector)
    r = INDEX.get(capability)
    if (
        not t
        or not receiver
        or receiver != window.platform_account_ref
        or not subject_id
        or not operation_id
    ):
        return out("denied", "binding_denied", "缺少当前实例、账号或受众绑定")
    if not r or not _eligible(r, t, connector):
        return out("unsupported", "scope_unavailable", "此产品/账号没有对应执行资格")
    if not isinstance(args, dict) or set(args) != set(r.fields):
        return out("denied", "invalid_arguments", "参数不符合该动作合同")
    for key, val in args.items():
        f = FIELDS[key]
        if f["type"] == "integer":
            valid = type(val) is int and f["minimum"] <= val <= f["maximum"]
        elif f["type"] == "array":
            valid = (
                isinstance(val, list)
                and f["minItems"] <= len(val) <= f["maxItems"]
                and all(
                    isinstance(item, str) and re.fullmatch(f["items"]["pattern"], item)
                    for item in val
                )
                and (not f.get("uniqueItems") or len(set(val)) == len(val))
            )
        else:
            valid = (
                isinstance(val, str)
                and 0 < len(val) <= f.get("maxLength", 1500)
                and bool(val.strip())
                and ("pattern" not in f or re.fullmatch(f["pattern"], val) is not None)
                and ("enum" not in f or val in f["enum"])
            )
        if not valid:
            return out("denied", "invalid_arguments", "参数不符合该动作合同")
    try:
        return await _perform(connector, window, t, r.name, args, operation_id)
    except ScopeError:
        return out("denied", "source_expired_or_wrong_audience", "来源过期、已处理或不属于本窗口")
    except ChannelError as exc:
        status = {
            ChannelErrorKind.unauthorized: "denied",
            ChannelErrorKind.unsupported: "unsupported",
            ChannelErrorKind.uncertain: "unknown",
        }.get(exc.kind, "failed")
        return out(status, "official_" + exc.kind.name, "平台未确认完成；未改走个人账号")


async def _perform(
    c: Any, w: Any, t: Target, name: str, a: dict[str, Any], oid: str
) -> dict[str, Any]:
    ref = w.connector_window_ref
    s = evidence.scope(w.actor_id, w.trusted_instance_key[1], c.configured_account_id)
    binding = getattr(c, "_official_binding", None)
    if binding and binding != s:
        return out("denied", "account_changed", "当前连接与窗口来源不一致")
    c._official_binding = s
    if name == "guild_events":
        return out(
            "observed",
            "verified_guild_events",
            "只读原受众已签名的事件，未变更平台状态",
            data={"events": await evidence.guild_events(c, s, ref)},
        )
    if name in GUILD:
        return await guild_business.execute(c, w, s, t, name, a)

    async def resolve_source(handle: str, kind: str, *, claim: str | None = None) -> dict[str, Any]:
        v = await evidence.resolve(c, s, ref, handle, kind)
        if v.get("mid") and not await evidence.active_source(c, w.id, v["mid"]):
            raise ScopeError("source_withdrawn")
        if claim:
            return await evidence.resolve(c, s, ref, handle, kind, claim=claim)
        return v

    if name in {"objects", "subscription"}:
        kinds = (
            {"subscription"}
            if name == "subscription"
            else {
                "event_reply",
                "media",
                "interaction",
                "request",
                "member",
                "left",
                "guild_msg",
                "push",
                "relation",
            }
        )
        rows = await evidence.entries(c, s, ref, kinds, include_values=True)
        clean = []
        # Changing a private chat's send or recall setting must not grant access
        # to signed relationship changes and unrelated button callbacks.
        grants = getattr(w, "tool_grants", {})
        visible_only = t.surface == "private" and name == "objects" and (
            grants is None or ("tools" in grants and set(grants["tools"]) <= {
                "qqbot_objects", "qqbot_c2c_reply", "qqbot_recall_own",
            })
        )
        for row in rows:
            v = row["value"]
            if visible_only and not v.get("mid"):
                continue
            if v.get("mid") and not await evidence.active_source(c, w.id, v["mid"]):
                continue
            clean.append(
                {
                    "ref": row["ref"],
                    "kind": row["kind"],
                    **{k: v[k] for k in ("event", "at", "template", "enabled", "mime") if k in v},
                }
            )
        return out(
            "observed", "bound_event_index", "当前窗口最近且尚可使用的来源", data={"items": clean}
        )
    if name == "profile":
        from connectors.qqbot.group_views import remember_push

        raw = await c.api_get(t.path + "/info")
        if not isinstance(raw, dict) or type(raw.get("allow_proactive_msg")) is not bool:
            return out("unknown", "incomplete_profile", "未取得本受众推送设置")
        await remember_push(c, s, ref, raw["allow_proactive_msg"], False)
        return out(
            "observed",
            "native_c2c_profile",
            "平台返回当前用户的资料",
            data={
                "name": str(raw.get("username") or "")[:96],
                "allows_push": raw["allow_proactive_msg"],
            },
        )
    if name in {
        "members",
        "requests",
        "blacklist",
        "member",
        "blacklist_add",
        "blacklist_remove",
        "mute_view",
    }:
        from connectors.qqbot.group_views import page

        state = await c.api_get(t.path + "/bot_state")
        if not isinstance(state, dict) or state.get("member_role") not in ("admin", "owner"):
            return out("denied", "admin_role_missing", "本 App 不是当前群的管理员")
        if name in {"members", "requests", "blacklist"}:
            return out(
                "observed",
                "native_group_page",
                "当前群的原生分页，后续仅用本窗口游标",
                data=await page(
                    c, s, ref, t, name, None if a["cursor"] == "first" else a["cursor"]
                ),
            )
        if name == "mute_view":
            raw = await c.api_get(t.path + "/restrict_chat_setting")
            rule = raw.get("global_rule") if isinstance(raw, dict) else None
            if (
                not isinstance(rule, dict)
                or rule.get("mode") not in ("none", "always", "schedule")
                or not isinstance(raw.get("members"), list)
            ):
                return out("unknown", "incomplete_mute_view", "平台未返回明确的群禁言状态")
            return out(
                "observed",
                "native_mute_state",
                "当前群禁言状态",
                data={"mode": rule["mode"], "restricted_members": len(raw["members"])},
            )
        v = await resolve_source(
            a["handle"], "blacklisted" if name == "blacklist_remove" else "member"
        )
        if name == "member":
            raw = await c.api_get(t.path + "/members/" + v["member"])
            if not isinstance(raw, dict) or raw.get("member_openid") != v["member"]:
                return out("unknown", "member_mismatch", "未核实当前成员资料")
            return out(
                "observed",
                "native_member_view",
                "当前群已观察成员的资料",
                data={
                    k: raw[k]
                    for k in ("username", "member_role", "bot")
                    if isinstance(raw.get(k), (str, bool))
                },
            )
        raw = await c._post(
            t.path + "/member_blacklist",
            {"op": "add" if name == "blacklist_add" else "del", "member_openids": [v["member"]]},
        )
        if not isinstance(raw, dict) or raw.get("fail_openids") != []:
            return out("unknown", "blacklist_result_missing", "未取得成功设置该对象的回执")
        return out("submitted", "blacklist_ack", "当前群黑名单设置已受理")
    if name in {"group_info", "group_bot_state"}:
        key = "info" if name == "group_info" else "bot_state"
        data = await c.api_get(t.path + "/" + key)
        if (
            not isinstance(data, dict)
            or (key == "info" and data.get("group_openid") != t.peer)
            or (key == "bot_state" and data.get("member_role") not in ("member", "admin", "owner"))
        ):
            return out("unknown", "unexpected_group_receipt", "平台资料与目标不匹配")
        if key == "bot_state" and type(data.get("allow_proactive_msg")) is bool:
            from connectors.qqbot.group_views import remember_push

            await remember_push(c, s, ref, data["allow_proactive_msg"], True)
        fields = (
            ("group_name", "group_class_text")
            if key == "info"
            else ("member_role", "allow_proactive_msg", "recv_msg_setting")
        )
        return out(
            "observed",
            "bound_group_state",
            "平台返回本群资料",
            data={k: data[k] for k in fields if isinstance(data.get(k), (str, bool))},
        )
    if name in {"group_review", "group_mute", "group_remove"}:
        original = await resolve_source(
            a["handle"], "request" if name == "group_review" else "member"
        )
        state = await c.api_get(t.path + "/bot_state")
        if not isinstance(state, dict) or state.get("member_role") not in ("admin", "owner"):
            return out("denied", "admin_role_missing", "本 App 不是当前群的管理员")
        if name in {"group_remove", "group_mute"}:
            actual = await c.api_get(t.path + "/members/" + original["member"])
            if (
                not isinstance(actual, dict)
                or actual.get("member_openid") != original["member"]
                or actual.get("member_role") != "member"
                or actual.get("bot") is not False
            ):
                return out(
                    "denied", "target_not_current_ordinary_member", "原对象当前不是已核实的普通成员"
                )
        event = await resolve_source(
            a["handle"], "request" if name == "group_review" else "member", claim=oid
        )
        if name == "group_review":
            receipt = await c._post(
                t.path + "/approval_join_request/" + event["member"],
                {"op": a["decision"], "join_request_id": event["token"]},
            )
            return empty_ack(
                receipt, "application_review_ack", "原入群申请的审批已受理；并非成员已加入"
            )
        if name == "group_remove":
            data = await c._post(
                t.path + "/batch_remove_members", {"member_openids": [event["member"]]}
            )
            if not isinstance(data, dict) or data.get("remove_members_result") != "success":
                return out("unknown", "missing_remove_result", "没有明确的移除回执")
            return out("submitted", "remove_request_ack", "平台受理移除；退群事件另计")
        change = {"op": "add" if a["minutes"] else "del", "member_openid": event["member"]}
        if a["minutes"]:
            change["mute_expire_at"] = (
                datetime.now(UTC) + timedelta(minutes=a["minutes"])
            ).isoformat()
        return empty_ack(
            await c._post(t.path + "/restrict_chat_setting", {"members": [change]}),
            "mute_ack",
            "原群成员禁言设置已受理",
        )
    if name == "button_ack":
        event = await resolve_source(a["handle"], "interaction", claim=oid)
        data = await c._request_with_retry(
            "PUT", "/interactions/" + event["id"], {"code": 0}, allow_retry=True
        )
        return empty_ack(data, "interaction_ack", "按钮回调已应答，不代表后续任务完成")
    if name == "event_reply":
        event = await resolve_source(a["handle"], "event_reply", claim=oid)
        return result_msg(
            await c._post(
                t.path + "/messages",
                {"msg_type": 0, "content": a["text"], "event_id": event["id"], "msg_seq": 1},
            )
        )
    if name in {"guild_pin", "guild_react", "guild_unreact", "guild_reactors"}:
        event = await resolve_source(a["handle"], "guild_msg")
        mid = event["mid"]
        tail = (
            f"/pins/{mid}" if name == "guild_pin" else f"/messages/{mid}/reactions/1/{a['emoji']}"
        )
        if name == "guild_reactors":
            import hashlib
            from urllib.parse import urlencode

            ctx = guild_business.Context(c, w, s, t, name, a)
            view = mid + ":" + a["emoji"]
            query = {"limit": "20"}
            if a["cursor"] != "first":
                reaction_page = await ctx.read("cursor", "reaction_page", channel=t.peer)
                if reaction_page.get("view") != view:
                    raise ScopeError("wrong_reaction_page")
                query = {"cookie": reaction_page["cookie"]}
            native = await ctx.request("GET", t.path + tail + "?" + urlencode(query))
            if (
                not isinstance(native, dict)
                or not isinstance(native.get("users"), list)
                or len(native["users"]) > 50
                or type(native.get("is_end")) is not bool
            ):
                return out("unknown", "invalid_reaction_list", "未取得该表态的有效列表")
            names = []
            for u in native["users"]:
                if not isinstance(u, dict) or not guild_business.gid(u.get("id")):
                    return out("unknown", "invalid_reaction_user", "无法核准表态用户列表")
                names.append(
                    {
                        "name": str(u.get("username", ""))[:96],
                        "member_ref": await ctx.remember(
                            "member", u["id"], label=u.get("username", "")
                        ),
                    }
                )
            next_ref = None
            if not native["is_end"]:
                cookie = native.get("cookie")
                if not isinstance(cookie, str) or not 0 < len(cookie) <= 1024:
                    return out("unknown", "missing_cursor", "表态名册未结束但没有下一页回执")
                next_ref = await ctx.remember(
                    "reaction_page",
                    hashlib.sha256(cookie.encode()).hexdigest(),
                    channel=t.peer,
                    extra={"view": view, "cookie": cookie},
                )
            return out(
                "observed",
                "native_reaction_users",
                "本页表态用户，不代表全体成员",
                data={"users": names, "next": next_ref, "complete": native["is_end"]},
            )
        if name in {"guild_react", "guild_unreact"}:
            code, ack = await c._request_with_retry(
                "PUT" if name == "guild_react" else "DELETE",
                t.path + tail,
                None,
                allow_retry=True,
                with_status=True,
            )
            if code != 204 or ack != {}:
                return out("unknown", "unconfirmed_reaction", "未收到目标表态的原生 204 回执")
            return out("succeeded", "guild_reaction_ack", "原消息表态更改已受理")
        data = await c._request_with_retry("PUT", t.path + tail, None, allow_retry=True)
        if (
            isinstance(data, dict)
            and data.get("channel_id") == t.peer
            and data.get("guild_id") == t.guild
            and mid in (data.get("message_ids") or [])
        ):
            return out("succeeded", "native_pin_membership", "本频道精华列表含该消息")
        return out("unknown", "pin_not_verified", "未核实精华列表中的原消息")
    if name == "guild_audio":
        info = await c.api_get(t.path)
        if (
            not isinstance(info, dict)
            or info.get("guild_id") != t.guild
            or info.get("id") != t.peer
            or info.get("type") != 2
        ):
            return out("denied", "wrong_channel_type", "当前不是已验证的音频子频道")
        # Only state transitions; do not accept a network audio URL from a model.
        status = {"pause": 1, "resume": 2, "stop": 3}[a["control"]]
        return empty_ack(
            await c._post(t.path + "/audio", {"status": status}),
            "audio_control_ack",
            "音频接口已受理；不等于播放完毕",
        )
    if name == "multipart":
        from connectors.qqbot.multipart import stage

        item = await resolve_source(a["handle"], "media")
        blob, mime = await c.fetch_media(item["url"])
        passive = c._take_passive(ref, None)
        if not passive:
            return out("denied", "no_passive_anchor", "本窗口无有效回复锚")
        info = await stage(c, t, blob, mime.split(";")[0].lower())
        if not await evidence.active_source(c, w.id, item["mid"]):
            return out(
                "denied", "source_withdrawn_after_staging", "附件已暂存但原消息现不可用，未发送"
            )
        return result_msg(
            await c._post(
                t.path + "/messages",
                {
                    "msg_type": 7,
                    "media": {"file_info": info},
                    "msg_id": passive[0],
                    "msg_seq": passive[1],
                },
            )
        )
    if name in {"c2c_reply", "group_reply", "guild_reply", "guild_dm_reply", "media_send"}:
        anchor = c._passive.get(ref)
        if not anchor:
            return out("denied", "no_passive_anchor", "未观察到本窗口的有效消息锚")
        msg = OutboundMessage(
            operation_id=oid, window_ref=ref, text=a.get("text", ""), reply_to=anchor.msg_id
        )
        if name == "media_send":
            item = await resolve_source(a["handle"], "media")
            blob, mime = await c.fetch_media(item["url"])
            mime = mime.split(";")[0].lower()
            typed = {
                "image/png": AttachmentKind.image,
                "image/jpeg": AttachmentKind.image,
                "audio/silk": AttachmentKind.audio,
                "video/mp4": AttachmentKind.video,
                "application/pdf": AttachmentKind.file,
            }
            if mime not in typed or len(blob) > 5_000_000:
                return out("unsupported", "unsupported_media", "该类型或大小不符合当前直传合同")
            msg.attachments.append(
                OutboundAttachment(
                    kind=typed[mime],
                    mime_type=mime,
                    ref="base64://" + base64.b64encode(blob).decode(),
                )
            )
        receipt = await c.send(msg)
        return result_msg({"id": receipt.platform_message_id})
    if name == "guild_dm_recall_own":
        dm_key = (ref, a["message"])
        if dm_key not in c._own_group_sends or c._own_group_sends.pop(dm_key) <= 0:
            return out("denied", "not_own_dm", "未找到本 App 在该私信的原生发送回执")
        status, data = await c._request_with_retry(
            "DELETE",
            t.path + "/messages/" + a["message"] + "?hidetip=false",
            None,
            allow_retry=True,
            with_status=True,
        )
        if status != 200 or data != {}:
            return out("unknown", "dm_recall_unconfirmed", "未确认私信撤回")
        return out("succeeded", "dm_recall_ack", "已撤回原频道私信；不代表对方没有读过")
    if name == "recall_own":
        from ling.ports.channel import RecallRequest

        receipt = await c.recall(
            RecallRequest(
                window_ref=ref, platform_message_id=a["message"], is_group=t.surface == "group"
            )
        )
        if str(receipt.state) == "recalled":
            return out("succeeded", "confirmed_own_recall", "平台已确认撤回本 App 自己的消息")
        return out(
            "unknown" if str(receipt.state) == "uncertain" else "denied",
            "own_recall_" + str(receipt.state),
            "撤回未获确认",
        )
    if name == "push":
        if not await evidence.push_allowed(c, ref):
            return out("denied", "push_not_witnessed", "没有该受众有效的主动推送许可")
        return result_msg(
            await c._post(t.path + "/messages", {"msg_type": 0, "content": a["text"]})
        )
    if name == "image_card":
        for k in ("url", "picture"):
            try:
                url = urlsplit(a[k])
                if (
                    url.scheme != "https"
                    or not url.hostname
                    or url.username
                    or url.password
                    or url.port not in (None, 443)
                ):
                    raise ValueError
            except ValueError:
                return out("denied", "invalid_card_url", "图文卡片仅接受公开 HTTPS 链接")
    anchor = c._take_passive(ref, None)
    if not anchor:
        return out("denied", "no_passive_anchor", "本窗口无有效回复锚；不自动改主动推送")
    body: dict[str, Any] = {"msg_id": anchor[0], "msg_seq": anchor[1]}
    if name == "stream":
        seed = {
            **body,
            "index": 0,
            "input_mode": "replace",
            "content_type": "markdown",
            "input_state": 1,
            "content_raw": a["opening"],
        }
        prefix = await c._post(t.path + "/stream_messages", seed)
        first = result_msg(prefix)
        if first["status"] != "succeeded":
            return first
        try:
            last = await c._post(
                t.path + "/stream_messages",
                {
                    **seed,
                    "index": 1,
                    "input_state": 10,
                    "stream_msg_id": first["evidence_ref"],
                    "content_raw": a["text"],
                },
            )
        except ChannelError:
            return out(
                "unknown",
                "partial_stream",
                "首片已受理，末片未确认；不重放首片",
                evidence_ref=first["evidence_ref"],
            )
        final = result_msg(last)
        if first.get("evidence_ref") != final.get("evidence_ref"):
            return out("unknown", "partial_stream", "首片已受理，末片流 ID 不匹配")
        return out(
            "succeeded",
            "native_stream_finished",
            "同一原生流的结束片已确认",
            evidence_ref=first["evidence_ref"],
        )
    if name == "typing":
        body.update(msg_type=6, input_notify={"input_type": 1, "input_second": a["seconds"]})
    elif name in {"markdown", "keyboard", "custom_keyboard"}:
        body.update(msg_type=2, markdown={"content": a["text"]})
        if name == "custom_keyboard":
            body["keyboard"] = {
                "content": {
                    "rows": [
                        {
                            "buttons": [
                                {
                                    "id": a["button"],
                                    "render_data": {
                                        "label": a["label"],
                                        "visited_label": a["label"],
                                        "style": 0,
                                    },
                                    "action": {
                                        "type": 1,
                                        "permission": {"type": 2},
                                        "data": a["button"],
                                    },
                                }
                            ]
                        }
                    ]
                }
            }
        if name == "keyboard":
            body["keyboard"] = {"id": a["template"]}
    elif name == "image_card":
        body.update(
            msg_type=8,
            card={
                "type": "tuwen",
                "content": {
                    "title": a["title"],
                    "description": a["text"],
                    "url": a["url"],
                    "pic_url": a["picture"],
                },
            },
        )
    else:
        return out("unsupported", "no_route", "没有已实现的官方路径")
    data = await c._post(t.path + "/messages", body)
    if name == "typing":
        if data == {} or result_msg(data)["status"] == "succeeded":
            return out("submitted", "typing_ack", "输入状态已受理，不表示消息已投递")
        return out("unknown", "typing_ack_missing", "输入状态未获确认")
    return result_msg(data)


async def describe_review_refs(
    db: Any, window: Any, subject: str, args: dict[str, Any], *, box: SecretBox | None = None
) -> dict[str, str]:
    """Owner review: unseal only a bound object label, never token/URL/button payload."""
    from ling.capabilities.qq_state import get_ref
    from ling.config import get_settings

    if not window or window.channel != "qqbot" or not subject or not window.trusted_instance_key:
        return {"target": "不可核准：缺少可信官方账号或会话"}
    ref = window.connector_window_ref or ""
    try:
        t = target(ref, ref.partition(":")[0])
    except ChannelError:
        return {"target": "不可核准：官方目标地址无效"}
    result = {
        "target": f"官方 App {window.platform_account_ref} · {t.surface} {t.peer}"
        + (f" · 频道 {t.guild}" if t.guild else "")
    }
    sc = evidence.scope(
        window.actor_id, window.trusted_instance_key[1], window.platform_account_ref
    )
    selected_channel = t.peer
    guild_keys = {
        "channel_ref": "channel",
        "channel_refs": "channel",
        "role_ref": "role",
        "member_ref": "member",
        "member_refs": "member",
        "announcement_ref": "announce",
        "thread_ref": "thread",
        "schedule_ref": "schedule",
        "pin_ref": "pin",
    }
    for key, kind in guild_keys.items():
        if key not in args:
            continue
        if key == "channel_ref" and args[key] == "current":
            result[key] = f"当前子频道 {selected_channel}"
            continue
        try:
            objects = []
            for handle in args[key] if key in {"member_refs", "channel_refs"} else [args[key]]:
                v, _ = await get_ref(
                    db,
                    sc,
                    box if box is not None else SecretBox(get_settings()),
                    handle,
                    {"qo_g_" + kind},
                    target=evidence.locator(ref),
                )
                if (
                    not t.guild
                    or v.get("guild") != t.guild
                    or (v.get("channel") and v["channel"] != selected_channel)
                ):
                    raise ScopeError("wrong_guild")
                if key == "channel_ref":
                    selected_channel = v["id"]
                objects.append(f"{str(v.get('label', ''))[:96]} ({v['id']})")
            result[key] = "已验证：" + ", ".join(objects)
        except (ScopeError, ValueError, TypeError, KeyError):
            result[key] = "不可核准：频道对象已过期或不属于当前受众"
    if "handle" not in args:
        return result
    keys = {
        "qo_" + kind
        for kind in (
            "media",
            "request",
            "member",
            "blacklisted",
            "guild_msg",
            "event_reply",
            "interaction",
        )
    }
    try:
        v, row = await get_ref(
            db,
            evidence.scope(
                window.actor_id, window.trusted_instance_key[1], window.platform_account_ref
            ),
            box if box is not None else SecretBox(get_settings()),
            args["handle"],
            keys,
            target=evidence.locator(ref),
        )
        if v.get("mid") and not await evidence.active_in(db, window.id, v["mid"]):
            raise ScopeError("withdrawn")
        kinds = {
            "request": "待审批入群申请",
            "member": "成员",
            "blacklisted": "黑名单成员",
            "guild_msg": "原子频道消息",
            "interaction": "按钮或菜单回调",
            "media": "原消息附带的媒体",
            "event_reply": "可回复的原事件",
        }
        result["handle"] = (
            "已验证："
            + kinds[row.kind[3:]]
            + " "
            + str(v.get("member") or v.get("mid") or v.get("id") or "")
        )
    except (ScopeError, ValueError, KeyError):
        result["handle"] = "不可核准：原对象已过期、被撤回或不在此窗口"
    return result
