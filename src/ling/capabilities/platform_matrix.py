"""各接入平台能力差异单一事实源（Platform Capability Matrix）。

所有关于「某平台是否支持表情包、语音消息、实时语音通话、语音打断、交互式确认、
主动推送」的判断必须以本模块为唯一事实源，避免在路由、渠道适配器与前端之间
各写一份硬编码分支而产生漂移。

未知渠道一律按最保守策略（fail-closed，所有能力位均为 ``False``）返回。
"""

from __future__ import annotations

from dataclasses import asdict, dataclass
from typing import Any, Literal

KnownChannel = Literal["web", "onebot", "qqbot", "wechat", "bilibili", "stage", "desktop"]


@dataclass(frozen=True)
class PlatformCapabilities:
    """单个接入平台的能力声明与降级说明。"""

    channel: str
    label: str
    supports_stickers: bool
    supports_voice_messages: bool
    supports_realtime_voice_call: bool
    supports_voice_barge_in: bool
    supports_interactive_confirmation: bool
    supports_proactive_push: bool
    sticker_degradation_note: str
    voice_call_degradation_note: str

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


PLATFORM_MATRIX: dict[str, PlatformCapabilities] = {
    "web": PlatformCapabilities(
        channel="web",
        label="Web 控制台",
        supports_stickers=True,
        supports_voice_messages=True,
        supports_realtime_voice_call=True,
        supports_voice_barge_in=True,
        supports_interactive_confirmation=True,
        supports_proactive_push=True,
        sticker_degradation_note="",
        voice_call_degradation_note="",
    ),
    "onebot": PlatformCapabilities(
        channel="onebot",
        label="OneBot / NapCat",
        supports_stickers=True,
        supports_voice_messages=True,
        supports_realtime_voice_call=False,
        supports_voice_barge_in=False,
        supports_interactive_confirmation=False,
        supports_proactive_push=True,
        sticker_degradation_note="",
        voice_call_degradation_note="OneBot / NapCat 仅支持异步语音消息，实时语音通话请前往 Web 控制台。",
    ),
    "qqbot": PlatformCapabilities(
        channel="qqbot",
        label="QQ 官方机器人",
        supports_stickers=False,
        supports_voice_messages=False,
        supports_realtime_voice_call=False,
        supports_voice_barge_in=False,
        supports_interactive_confirmation=False,
        supports_proactive_push=False,
        sticker_degradation_note="QQ 官方机器人受开放平台媒体白名单限制，自动降级为纯文本表达。",
        voice_call_degradation_note="QQ 官方机器人不支持实时语音通话与语音打断，已自动降级为文字回复。",
    ),
    "wechat": PlatformCapabilities(
        channel="wechat",
        label="微信",
        supports_stickers=True,
        supports_voice_messages=True,
        supports_realtime_voice_call=False,
        supports_voice_barge_in=False,
        supports_interactive_confirmation=False,
        supports_proactive_push=False,
        sticker_degradation_note="",
        voice_call_degradation_note="微信渠道不支持实时语音通话，已自动降级为语音消息或文字回复。",
    ),
    "bilibili": PlatformCapabilities(
        channel="bilibili",
        label="B站",
        supports_stickers=False,
        supports_voice_messages=False,
        supports_realtime_voice_call=False,
        supports_voice_barge_in=False,
        supports_interactive_confirmation=False,
        supports_proactive_push=False,
        sticker_degradation_note="B站弹幕与评论区不支持自定义表情包图片，自动降级为纯文本表达。",
        voice_call_degradation_note="B站渠道不支持实时语音通话，请通过 Web 控制台发起通话。",
    ),
    "stage": PlatformCapabilities(
        channel="stage",
        label="直播舞台",
        supports_stickers=False,
        supports_voice_messages=False,
        supports_realtime_voice_call=False,
        supports_voice_barge_in=False,
        supports_interactive_confirmation=False,
        supports_proactive_push=True,
        sticker_degradation_note="直播舞台画面通过立绘表情与字幕演出，不发送聊天表情包图片。",
        voice_call_degradation_note="直播舞台不支持双向实时语音通话与打断，仅支持舞台播报。",
    ),
    "desktop": PlatformCapabilities(
        channel="desktop",
        label="Windows 桌面",
        supports_stickers=False,
        supports_voice_messages=False,
        supports_realtime_voice_call=False,
        supports_voice_barge_in=False,
        supports_interactive_confirmation=False,
        supports_proactive_push=True,
        sticker_degradation_note="Windows 桌面端聚焦伴生操作与通知，自动降级为纯文本提示。",
        voice_call_degradation_note="Windows 桌面端不支持实时语音通话，请前往 Web 控制台使用。",
    ),
}


def get_platform_capabilities(channel: str) -> PlatformCapabilities:
    """按渠道标识查询平台能力；未知渠道按全 False fail-closed 返回。"""
    normalized = (channel or "").strip().lower()
    if normalized in PLATFORM_MATRIX:
        return PLATFORM_MATRIX[normalized]
    display_channel = normalized or "unknown"
    return PlatformCapabilities(
        channel=display_channel,
        label=f"未知平台 ({display_channel})" if normalized else "未知平台",
        supports_stickers=False,
        supports_voice_messages=False,
        supports_realtime_voice_call=False,
        supports_voice_barge_in=False,
        supports_interactive_confirmation=False,
        supports_proactive_push=False,
        sticker_degradation_note="未知平台未声明表情包支持，按安全降级策略仅发送纯文本。",
        voice_call_degradation_note="未知平台未声明实时语音通话支持，按安全降级策略关闭通话能力。",
    )


def list_platform_capabilities() -> list[dict[str, Any]]:
    """按规范顺序返回全部已知平台的能力矩阵字典列表。"""
    return [cap.to_dict() for cap in PLATFORM_MATRIX.values()]
