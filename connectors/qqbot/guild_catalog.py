"""Typed guild business actions. Each route has one installed scope and its own receipts.

No supplied method, URL or arbitrary request body. IDs other than the current
channel/guild are opaque, observed and bound to the original audience. Special
"group"/"guild"/channel-DM identities are not substitutable.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any


@dataclass(frozen=True)
class GuildOp:
    label: str
    scope: str
    fields: tuple[str, ...]
    write: bool
    doc: str


D = "server-inter/channel/"
A = "autogen/api/"


def g(label: str, scope: str, fields: str, write: bool, src: str) -> GuildOp:
    return GuildOp(
        label,
        scope,
        tuple(fields.split()),
        write,
        src if src.startswith("autogen") else D + src + ".html",
    )


GUILD = {
    "guild_dm_open": g(
        "与本频道已见成员建立频道私信会话（不发消息）",
        "guild_dm",
        "member_ref",
        True,
        "message/dms",
    ),
    "guild_recall_source": g(
        "撤回本子频道中已见的原消息（保留撤回提示）",
        "guild_moderation",
        "handle",
        True,
        "message/recall",
    ),
    "guild_info": g("读取当前频道资料", "guild_channel", "", False, A + "guilds_guild_id.get.html"),
    "channel_info": g(
        "读取原子频道资料",
        "guild_channel",
        "channel_ref",
        False,
        A + "channels_channel_id.get.html",
    ),
    "channel_list": g(
        "查看本频道的公开子频道和当前子频道",
        "guild_channel",
        "",
        False,
        A + "guilds_guild_id_channels.get.html",
    ),
    "channel_create": g(
        "创建公开子频道",
        "guild_manage",
        "name channel_kind",
        True,
        A + "guilds_guild_id_channels.post.html",
    ),
    "channel_rename": g(
        "修改所选子频道名称",
        "guild_manage",
        "channel_ref name",
        True,
        A + "channels_channel_id.patch.html",
    ),
    "channel_delete": g(
        "删除所选子频道", "guild_manage", "channel_ref", True, A + "channels_channel_id.delete.html"
    ),
    "guild_settings": g(
        "查看频道消息频率设置", "guild_channel", "", False, "speak/setting/message_setting"
    ),
    "guild_roles": g("查看本频道身份组", "guild_roles", "", False, "role-group/get_guild_roles"),
    "role_create": g(
        "创建普通频道身份组", "guild_roles", "name", True, "role-group/post_guild_role"
    ),
    "role_rename": g(
        "修改已观察频道身份组名称",
        "guild_roles",
        "role_ref name",
        True,
        "role-group/patch_guild_role",
    ),
    "role_delete": g(
        "删除已观察的非内建身份组", "guild_roles", "role_ref", True, "role-group/delete_guild_role"
    ),
    "guild_members": g(
        "翻页查看频道成员（私域）", "guild_members", "cursor", False, "role/member/get_members"
    ),
    "role_members": g(
        "查看指定身份组成员（私域）",
        "guild_members",
        "role_ref cursor",
        False,
        "role/member/get_role_members",
    ),
    "guild_member": g(
        "查看已观察频道成员", "guild_members", "member_ref", False, "role/member/get_member"
    ),
    "guild_remove_member": g(
        "移除指定非管理员，不拉黑、不删历史（私域）",
        "guild_members",
        "member_ref",
        True,
        "role/member/delete_member",
    ),
    "role_assign": g(
        "向成员授予已观察的身份组",
        "guild_roles",
        "member_ref role_ref channel_ref",
        True,
        "role-group/put_guild_member_role",
    ),
    "role_unassign": g(
        "移除成员的指定身份组",
        "guild_roles",
        "member_ref role_ref channel_ref",
        True,
        "role-group/delete_guild_member_role",
    ),
    "role_permissions": g(
        "查看子频道身份组权限",
        "guild_permissions",
        "channel_ref role_ref",
        False,
        "role-group/channel_permissions/get_channel_roles_permissions",
    ),
    "member_permissions": g(
        "查看子频道成员权限",
        "guild_permissions",
        "channel_ref member_ref",
        False,
        "role-group/channel_permissions/get_channel_permissions",
    ),
    "role_permission_edit": g(
        "调整身份组在所选子频道的可看/发言权限",
        "guild_permissions",
        "channel_ref role_ref permission change",
        True,
        "role-group/channel_permissions/put_channel_roles_permissions",
    ),
    "member_permission_edit": g(
        "调整成员在所选子频道的可看/发言权限",
        "guild_permissions",
        "channel_ref member_ref permission change",
        True,
        "role-group/channel_permissions/put_channel_permissions",
    ),
    "guild_mute_member": g(
        "设置/解除指定频道成员禁言",
        "guild_moderation",
        "member_ref duration",
        True,
        "speak/patch_guild_member_mute",
    ),
    "guild_mute_selected": g(
        "设置/解除指定多个频道成员禁言",
        "guild_moderation",
        "member_refs duration",
        True,
        "speak/patch_guild_mute_multi_member",
    ),
    "guild_mute_all": g(
        "设置/解除全频道禁言", "guild_moderation", "duration", True, "speak/patch_guild_mute"
    ),
    "guild_recommend": g(
        "替换全频道公告为最多三个已见公开子频道的推荐",
        "guild_announcements",
        "audience channel_refs introductions",
        True,
        "content/announces/post_guild_announces",
    ),
    "guild_announcements_clear": g(
        "清空当前全频道公告（不是删除某条已选消息）",
        "guild_announcements",
        "",
        True,
        "content/announces/delete_guild_announces",
    ),
    "guild_announcement": g(
        "用当前公开子频道原消息设置全频道公告（会替换原公告）",
        "guild_announcements",
        "handle",
        True,
        "content/announces/post_guild_announces",
    ),
    "guild_announcement_remove": g(
        "移除已核实原消息的全频道公告",
        "guild_announcements",
        "announcement_ref",
        True,
        "content/announces/delete_guild_announces",
    ),
    "pins": g(
        "列出所选子频道精华", "guild_pins", "channel_ref", False, "content/pins/get_pins_message"
    ),
    "unpin": g(
        "移除所选子频道的原精华消息",
        "guild_pins",
        "channel_ref pin_ref",
        True,
        "content/pins/delete_pins_message",
    ),
    "mic_join": g(
        "在已核实的语音子频道上麦", "guild_audio", "channel_ref", True, "content/audio/put_mic"
    ),
    "mic_leave": g(
        "从已核实的语音子频道下麦", "guild_audio", "channel_ref", True, "content/audio/delete_mic"
    ),
    "channel_online": g(
        "读取语音/直播子频道在线人数", "guild_audio", "channel_ref", False, "role/get_online_nums"
    ),
    "forum_threads": g(
        "读取私域论坛子频道帖子列表",
        "guild_forum",
        "channel_ref",
        False,
        "content/forum/get_threads_list",
    ),
    "forum_read": g(
        "打开原论坛帖子", "guild_forum", "channel_ref thread_ref", False, "content/forum/get_thread"
    ),
    "forum_publish": g(
        "在原论坛发纯文本帖（仅确认提交任务）",
        "guild_forum",
        "channel_ref title text",
        True,
        "content/forum/put_thread",
    ),
    "forum_delete": g(
        "删除原论坛已观察帖子",
        "guild_forum",
        "channel_ref thread_ref",
        True,
        "content/forum/delete_thread",
    ),
    "schedules": g(
        "读取所选日程子频道的日程",
        "guild_calendar",
        "channel_ref",
        False,
        "content/schedule/get_schedules",
    ),
    "schedule": g(
        "读取所选日程详情",
        "guild_calendar",
        "channel_ref schedule_ref",
        False,
        "content/schedule/get_schedule",
    ),
    "schedule_create": g(
        "在原日程子频道创建日程",
        "guild_calendar",
        "channel_ref name start_ms end_ms",
        True,
        "content/schedule/post_schedule",
    ),
    "schedule_edit": g(
        "更改原日程的名称和起止时间",
        "guild_calendar",
        "channel_ref schedule_ref name start_ms end_ms",
        True,
        "content/schedule/patch_schedule",
    ),
    "schedule_delete": g(
        "删除原日程子频道的指定日程",
        "guild_calendar",
        "channel_ref schedule_ref",
        True,
        "content/schedule/delete_schedule",
    ),
    "share_link": g(
        "生成当前 App 的官方分享链接，不发送给任何人",
        "robot_share",
        "",
        False,
        A + "v2_generate_url_link.post.html",
    ),
}
REF = {"type": "string", "pattern": "^qr_[a-f0-9]{40}$"}
SCHEMAS: dict[str, dict[str, Any]] = {
    **{n: REF for a in GUILD.values() for n in a.fields if n.endswith("_ref")},
    "channel_ref": {
        "type": "string",
        "pattern": "^(current|qr_[a-f0-9]{40})$",
        "description": "current 或已见公开子频道句柄",
    },
    "member_refs": {
        "type": "array",
        "items": REF,
        "uniqueItems": True,
        "minItems": 1,
        "maxItems": 20,
    },
    "channel_refs": {
        "type": "array",
        "items": REF,
        "minItems": 1,
        "maxItems": 3,
        "uniqueItems": True,
    },
    "introductions": {
        "type": "array",
        "items": {"type": "string", "pattern": "^[^\r\n]{1,96}$"},
        "minItems": 1,
        "maxItems": 3,
    },
    "audience": {"type": "string", "enum": ["members", "welcome"]},
    "name": {"type": "string", "minLength": 1, "maxLength": 96},
    "channel_kind": {"type": "string", "enum": ["text", "audio", "forum"]},
    "duration": {"type": "integer", "minimum": 0, "maximum": 86400},
    "permission": {"type": "string", "enum": ["view", "speak"]},
    "change": {"type": "string", "enum": ["add", "remove"]},
    **{
        k: {"type": "integer", "minimum": 1_000_000_000_000, "maximum": 4_102_444_800_000}
        for k in ("start_ms", "end_ms")
    },
}
