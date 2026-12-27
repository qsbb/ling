"""OneBot V11 消息解析与构造。

OneBot 的 ``message`` 字段有两种等价形态：
- **字符串格式**：CQ 码，如 ``你好[CQ:at,qq=123]``
- **数组格式**：``[{"type":"text","data":{"text":"你好"}}, {"type":"at",...}]``

适配器必须两种都收（不同实现的默认配置不同），发送时统一用数组格式
（避免用户输入的文本里恰好含 ``[CQ:`` 被误解析成指令）。
"""

from __future__ import annotations

import hashlib
import json
import logging
import re
import unicodedata
from collections.abc import Iterator
from dataclasses import dataclass, field
from html import escape
from urllib.parse import urlsplit

from ling.contracts.v1 import (
    MAX_PLATFORM_MENTION_REFS,
    InputAttachment,
    InputPart,
    Modality,
    StickerIdentity,
    media_ref_is_valid,
    valid_platform_mention_ref,
)
from ling.domains.world.bili_video import parse_video_url

logger = logging.getLogger("ling.connectors.onebot.message")

# CQ 码： escaped 字符按 OneBot 规范处理（&#91; &#93; &#44; &amp;）
_CQ_RE = re.compile(r"\[CQ:([a-zA-Z0-9_.-]+)((?:,[^\]]*)?)\]")
_CQ_UNESCAPE = (("&#91;", "["), ("&#93;", "]"), ("&#44;", ","), ("&amp;", "&"))

# 带媒体的消息段 → 正文占位。
#
# ## 为什么占位是英文标记，而不是 `[语音]`
#
# `kernel/bridge.py` 的 `_MEDIA_MARKERS`（`\[(?:image|voice|video|file)\]`）
# 用这批英文标记剥掉占位、判断"这条消息里有没有真话"：只发一张图/一条语音时
# 正文只剩占位，剥不掉就会被当成用户发言去回复（那是真实缺陷，注释在
# bridge.py:512）。占位换成 `[语音]` 会让那条判断失效。
#
# 所以：**机器读的部分保持英文段名**（`[voice]`），中文的"这是一条语音"
# 由 `media_segment_label()` 提供给需要人话的调用方与模型提示文本。
# `record` 是 OneBot v11 规范里的语音段名（NapCat 发的就是它），`voice`
# 只是老 CQ 码时代的别名——两者同一条分支、同一套 `media_refs` 规则。
_MEDIA_SEGMENTS = ("image", "voice", "record", "video", "file")

# 段名 → 中文人话（给模型提示 / 诊断日志用）。
_MEDIA_LABELS = {
    "image": "图片",
    "voice": "语音",
    "record": "语音",
    "video": "视频",
    "file": "文件",
    "mface": "表情包",
    "face": "表情",
}


def media_segment_label(seg_type: str) -> str:
    """段名 → 中文人话；不认识的段名原样返回。"""
    return _MEDIA_LABELS.get(seg_type, seg_type)


# Keep clickable objects bound to their exact authored source. Never expose/store a URL in
# attachment metadata; a rendered domain alone cannot authorize a network request.
CHAT_URL_TAIL = r"""[^\s<>"'《》「」【】（），。；！、：？]+"""
CHAT_HTTP_URL = re.compile(r"https?://" + CHAT_URL_TAIL, re.IGNORECASE)


def source_links(text: str) -> dict[str, tuple[str, str]]:
    from ling.capabilities.web_read import PublicWebReadError, _checked_url

    result: dict[str, tuple[str, str]] = {}
    for match in CHAT_HTTP_URL.finditer(text):
        value = match.group().rstrip(".,，。;；!！")
        try:
            checked = _checked_url(value)
        except PublicWebReadError:
            continue
        key = hashlib.sha256(value.encode()).hexdigest()
        result[key] = (value, checked.host)
        if len(result) >= 128:
            break
    return result


@dataclass
class ParsedMessage:
    """解析结果：给模型看的文本 + 结构化元信息。"""

    text: str = ""
    display_text: str = ""
    mention_ids: list[str] = field(default_factory=list)
    # Separate from the legacy display and addressed-to-actor interpretation.
    native_mention_refs: list[str] = field(default_factory=list)
    attachments: list[InputAttachment] = field(default_factory=list)
    parts: list[InputPart] = field(default_factory=list)
    media_refs: list[str] = field(default_factory=list)
    # 是否 @ 了机器人自己（群聊接话判断的关键线索）
    mentions_self: bool = False
    has_at_segment: bool = False
    # 引用的消息 id（QQ 的"回复"），用于在群里判断"是不是在跟我说话"
    reply_to_message_id: str | None = None
    forward_ids: list[str] = field(default_factory=list)
    sticker_refs: list[str] = field(default_factory=list)
    has_link_card: bool = False

    def link_items(self) -> list[InputAttachment]:
        """Text and recognized rendered share cards only; never turn a media URL into a link."""
        return [
            InputAttachment(kind="link", segment_type="link", display_name=host, file_id=key)
            for key, (_, host) in source_links(self.text).items()
        ][:max(0, 128 - len(self.attachments))]

    def modality(self) -> Modality:
        if self.media_refs and not self.text.strip():
            return Modality.text  # 纯媒体也走 text 车道，媒体走 media_refs
        return Modality.text


def _cq_unescape(value: str) -> str:
    for entity, char in _CQ_UNESCAPE:
        value = value.replace(entity, char)
    return value


def _parse_cq_params(raw: str) -> dict[str, str]:
    out: dict[str, str] = {}
    for chunk in raw.lstrip(",").split(","):
        if not chunk:
            continue
        key, _, val = chunk.partition("=")
        out[key.strip()] = _cq_unescape(val)
    return out


def parse_message(message: object, *, self_id: str | None = None,
                  mention_names: dict[str, str] | None = None,
                  forward_texts: Iterator[str] | None = None) -> ParsedMessage:
    """解析 OneBot 的 message 字段（字符串或数组）。"""
    if isinstance(message, str):
        return _parse_string(message, self_id, mention_names or {}, forward_texts)
    if isinstance(message, list):
        return _parse_array(message, self_id, mention_names or {}, forward_texts)
    return ParsedMessage()


def _parse_string(
    message: str, self_id: str | None, names: dict[str, str], forwards: Iterator[str] | None,
) -> ParsedMessage:
    result = ParsedMessage()
    cursor = 0
    for match in _CQ_RE.finditer(message):
        if match.start() > cursor:
            _append_text(result, _cq_unescape(message[cursor : match.start()]))
        _handle_segment(result, match.group(1), _parse_cq_params(match.group(2)), self_id, names, forwards)
        cursor = match.end()
    if cursor < len(message):
        _append_text(result, _cq_unescape(message[cursor:]))
    return result


def _parse_array(
    segments: list[object], self_id: str | None, names: dict[str, str], forwards: Iterator[str] | None,
) -> ParsedMessage:
    result = ParsedMessage()
    for seg in segments:
        if not isinstance(seg, dict):
            continue
        seg_type = str(seg.get("type") or "")
        data = seg.get("data")
        _handle_segment(result, seg_type, data if isinstance(data, dict) else {}, self_id, names, forwards)
    return result


def _field(value: object, limit: int = 200) -> str | None:
    if not isinstance(value, (int, str)) or isinstance(value, bool):
        return None
    return "".join(c for c in str(value)[:limit * 2] if not unicodedata.category(c).startswith("C")).strip()[:limit] or None


def _opaque(value: object, limit: int) -> str | None:
    # Never shorten or repair an identifier: that could address a different file.
    if not isinstance(value, (str, int)) or isinstance(value, bool):
        return None
    raw = str(value)
    return raw if raw and len(raw) <= limit and raw == _field(raw, limit) else None


def _forward_id(data: dict) -> str | None:
    raw = data.get("id") or data.get("forward_id")
    if isinstance(raw, (str, int)) and not isinstance(raw, bool):
        return _opaque(str(raw).strip(), 256)
    return None


def _attachment(t: str, d: dict) -> InputAttachment | None:
    kinds = {"file": "file", "onlinefile": "onlinefile", "image": "image", "voice": "audio",
             "record": "audio", "video": "video", "mface": "emoji", "forward": "forward"}
    if t not in kinds:
        return None
    k = kinds[t]
    url = _opaque(d.get("url"), 2048) if t not in {"file", "onlinefile"} else None
    if url and not url.startswith("https://"):
        url = None
    raw = d.get("fileSize" if t == "onlinefile" else "file_size")
    raw_size = str(raw)
    size = int(raw_size) if len(raw_size) <= 19 and raw_size.isascii() and raw_size.isdigit() else None
    file_id = (_forward_id(d) if t == "forward" else
               _opaque(d.get("file_id"), 512) if t == "file" else None)
    if t in {"image", "record", "voice"}:
        # SnowLuma uses the segment's file as its media-cache key. Keep a bare
        # identifier only. A signed URL, filesystem path or blob is not a key.
        cache = _opaque(d.get("file_id") or d.get("file"), 512)
        if cache and re.fullmatch(r"[a-zA-Z0-9_+.=-]+", cache) and ".." not in cache and cache != ".":
            file_id = cache
    name = _field(d.get("file" if t == "file" else "fileName")) if k in {"file","onlinefile"} else None
    ref = str(d.get("url") or d.get("file") or "") if k in {"image","emoji","audio","video"} else ""
    sticker = None
    package = _opaque(d.get("emoji_package_id"), 200)
    emoji = _opaque(d.get("emoji_id"), 200)
    if t == "mface" or (t == "image" and ((package and emoji) or str(d.get("sub_type")) == "1")):
        k = "emoji"
        name = (_field(d.get("summary"), 200) or "").strip("[]【】").strip()[:40]
        generic = not name or name in {"动画表情", "商城表情", "表情包", "表情", "收藏表情"}
        name = None if generic else name
        sticker = StickerIdentity(source="market" if t == "mface" or package and emoji else "favorite",
                                 package_id=package, emoji_id=emoji, key=_opaque(d.get("key"),256),
                                 name_generic=generic)
    return InputAttachment(kind=k, segment_type=t, display_name=name,  # type: ignore[arg-type]
                           size_bytes=size if size is None or size < 2**63 else None, file_id=file_id, url=url,
                           media_ref=ref if ref and media_ref_is_valid(ref) else None, sticker=sticker,
                           is_dir=str(d.get("isDir")).lower() in {"true","1"} if t == "onlinefile" else None,
                           element_id=_opaque(d.get("elementId"),128) if t == "onlinefile" else None,
                           msg_id=_opaque(d.get("msgId"),128) if t == "onlinefile" else None)


def _append_attachment_marker(result: ParsedMessage, marker: str, a: InputAttachment) -> None:
    # Keep the synthetic marker out of an adjacent URL. Brackets typed in the URL
    # itself belong to the author and must survive both storage and later reads.
    if "://" in result.text and any(m.end() == len(result.text) for m in CHAT_HTTP_URL.finditer(result.text)):
        result.text += " "
    result.text += marker
    label = {"file":"文件","onlinefile":"在线文件夹" if a.is_dir else "在线文件",
             "audio":"语音","image":"图片","video":"视频","emoji":"表情包"}.get(a.kind, "附件")
    result.display_text += "[" + label + ("：" + escape(a.display_name, quote=False) if a.display_name else "") + "]"


def _handle_segment(
    result: ParsedMessage, seg_type: str, data: dict, self_id: str | None,
    names: dict[str, str], forwards: Iterator[str] | None,
) -> None:
    att = _attachment(seg_type, data)
    if att is not None and len(result.attachments) < 128:
        result.attachments.append(att)
    if seg_type in {"file", "onlinefile"} and att is not None:
        _append_attachment_marker(result, "[file]", att)
    elif seg_type == "text":
        _append_text(result, str(data.get("text") or ""))
    elif seg_type == "at":
        qq = str(data.get("qq") or "")
        if (
            valid_platform_mention_ref(qq) and qq not in result.native_mention_refs
            and len(result.native_mention_refs) < MAX_PLATFORM_MENTION_REFS
        ):
            result.native_mention_refs.append(qq)
        result.has_at_segment = result.has_at_segment or bool(qq)
        if qq and qq != "all":
            result.mention_ids.append(qq)
        if self_id and qq == str(self_id):
            result.mentions_self = True
            result.display_text += f"@{names.get(qq, qq)}"
            return
        if qq and qq != "all":
            _append_text(result, f"@{names.get(qq, qq)}")
    elif seg_type == "reply":
        reply_id = data.get("id")
        if reply_id is not None:
            result.reply_to_message_id = str(reply_id)
    elif seg_type in _MEDIA_SEGMENTS:
        # `record` 是 OneBot **v11 规范**里的语音段名（NapCat 发的就是它）；
        # `voice` 只是老 CQ 码时代的别名。两者必须走同一条分支——否则语音
        # 整条被静默丢掉，模型连"用户发过语音"都不知道。
        ref = str(data.get("url") or data.get("file") or "")
        if ref:
            # 坏引用只丢**这个附件**，不丢整条消息：契约层会拒绝带坏引用的
            # 信封，而正文对用户仍然有价值——"这图什么意思"不该跟着一张
            # 打不开的图片一起消失。过滤规则与 `MediaRef` 同一份。
            if media_ref_is_valid(ref):
                result.media_refs.append(ref)
                modality = {"record": Modality.audio, "voice": Modality.audio,
                            "image": Modality.image, "video": Modality.video}.get(seg_type)
                if modality is not None:
                    result.parts.append(InputPart(modality=modality, media_ref=ref))
            else:
                logger.warning(
                    "丢弃不合格的媒体引用（类型 %s，长度 %d）：只影响该附件",
                    seg_type,
                    len(ref),
                )
            # 占位用**规范段名**：`record` 也写成 `[voice]`，与老别名同一形态，
            # `bridge._MEDIA_MARKERS` 才能把它从"有没有真话"的判断里剥掉。
        if att is not None:
            _append_attachment_marker(result, "[voice]" if seg_type == "record" else f"[{seg_type}]", att)
        if seg_type == "image":
            market_face = data.get("emoji_package_id") and data.get("emoji_id")
            if str(data.get("sub_type")) == "1" or market_face:
                _append_sticker_ref(result, data)
    elif seg_type == "mface":
        _append_sticker_ref(result, data)
        # 表情包：有的实现只给 `summary`、不给 `url`。无论有没有 url 都要留下
        # 提示——表情包是用户表达的一部分，不能整条消失；有 url 时顺带进
        # `media_refs`，坏引用照旧只丢该附件。
        ref = str(data.get("url") or data.get("file") or "")
        if ref:
            if media_ref_is_valid(ref):
                result.media_refs.append(ref)
            else:
                logger.warning(
                    "丢弃不合格的媒体引用（类型 %s，长度 %d）：只影响该附件",
                    seg_type,
                    len(ref),
                )
        if att is not None:
            _append_attachment_marker(result, "[表情包]", att)
    elif seg_type == "face":
        face_id = _opaque(data.get("id"), 16)
        if face_id and face_id.isascii() and face_id.isdecimal() and len(result.attachments) < 128:
            result.attachments.append(InputAttachment(
                kind="emoji", segment_type="face", element_id=face_id,
                display_name="QQ 表情",
            ))
        _append_text(result, "[表情]")
    elif seg_type == "json":
        label, locator = _card_text(data.get("data"))
        _append_text(result, label)
        if locator:
            # Store the exact authored public locator in the source message, not the
            # display label or attachment metadata. Open resolves it again by digest.
            result.text += f" {locator} "
            result.has_link_card = True
    elif seg_type == "forward":
        forward_id = _forward_id(data)
        summary = "[合并转发记录]"
        if forward_id:
            result.forward_ids.append(forward_id)
            if forwards is not None:
                summary = next(forwards, summary)
        _append_text(result, summary)
    # dice / rps / shake / share / location 等**明确不处理**：没有可读文本，
    # 也没有可下载的媒体（`share` / `location` 的 url 是外部网页或坐标，
    # 不是附件），硬塞进正文只会让模型困惑。


def _card_text(raw: object) -> tuple[str, str]:
    from ling.capabilities.web_read import PublicWebReadError, _checked_url
    try:
        if isinstance(raw, str) and raw.lstrip().startswith(r'{\"'):
            raw = json.loads(f'"{raw.strip()}"')
        for _ in range(2):
            if not isinstance(raw, str):
                break
            raw = json.loads(raw)
    except (ValueError, RecursionError):
        return "", ""
    if not isinstance(raw, dict):
        return "", ""
    meta = raw.get("meta")
    if not isinstance(meta, dict):
        return "", ""
    miniapp = raw.get("app") in ("com.tencent.miniapp_01", "com.tencent.miniapp")
    keys = ("detail_1", "notification") if miniapp else ("detail_1", "music", "news")
    read = _miniapp_field if miniapp else _card_field
    for key in keys:
        fields = meta.get(key)
        if not isinstance(fields, dict):
            continue
        title = read(fields, "title", "desc", "name")
        summary = read(fields, "summary", "description", "desc")
        urls: tuple[object, ...]
        web = None
        if miniapp:
            info = fields.get("appInfo")
            author = read(fields, "appName", "source")
            if not author and isinstance(info, dict):
                author = read(info, "appName")
            author = author or read(raw, "desc")
            # detail_1.url 通常是启动小程序的私有路径，只有已识别的专用卡片才解释它。
            web = (
                fields.get("qqdocurl") or fields.get("webUrl")
                or fields.get("jumpUrl") or fields.get("jump_url")
            )
            urls = (web, fields.get("url"), fields.get("musicUrl")) if key == "detail_1" else ()
        else:
            author = read(fields, "author", "artist", "singer", "publisher", "source", "tag")
            if key == "news":
                # 新闻卡片由主跳转链接决定来源，别名只用于主字段缺省的卡片。
                urls = (fields.get("jumpUrl") or fields.get("jump_url") or fields.get("url"),)
            else:
                urls = tuple(
                    fields.get(name) for name in ("qqdocurl", "jumpUrl", "jump_url", "url", "musicUrl")
                )
        label = ""
        for url in urls:
            if not isinstance(url, str):
                continue
            ref = parse_video_url(url)
            if ref is not None:
                if key == "detail_1":
                    title = read(fields, "desc", "title", "name")
                    author = author or read(fields, "title")
                return _format_card("分享了B站视频", title, author, summary, url=ref.url), ""
            try:
                link = urlsplit(url)
                host = link.hostname or ""
            except ValueError:
                continue
            if link.scheme not in {"http", "https"} or link.netloc.lower() != host:
                continue
            if host == "music.163.com" or host.endswith(".music.163.com"):
                label = "网易云音乐"
            elif host in {"y.qq.com", "i.y.qq.com", "c.y.qq.com", "music.qq.com"}:
                label = "QQ音乐"
            elif host == "mp.weixin.qq.com":
                label = "公众号文章"
            if not title:
                continue
            if miniapp:
                locator = _miniapp_web_url(url) if url == web or label else ""
                if label or locator:
                    return _format_card(label or "QQ小程序", title, author, summary), locator
                continue
            locator = ""
            if (label or key == "news") and not host.endswith(".invalid"):
                try:
                    _checked_url(url)
                except PublicWebReadError:
                    pass
                else:
                    locator = url
            if label or locator:
                return _format_card(label or "链接卡片", title, author, summary), locator
        if miniapp and title:
            return _format_card("QQ小程序", title, author, summary), ""
    return "", ""


_MINIAPP_PRIVATE = re.compile(
    r"[{}<>\\]|://|(?:^|\s)/\S|\[CQ:"
    r"|Bearer\s+|(?:cookie|token|rkey|authorization|password|skey|ticket|session_id|api_key)\s*[:=]",
    re.I,
)
_MINIAPP_NON_TEXT = re.compile(
    r'(?:pages?|\.[a-z]{2,})/|^\s*\[\s*["\[\d]'
    r"|(?:system|developer|assistant|user|系统|指令)\s*:"
    r"|ignore\s+(?:all\s+|previous\s+|above\s+)*instructions?\b"
    r"|忽略(?:以上|之前|前面|所有)?的?(?:系统)?(?:指令|提示|规则)",
    re.I,
)


def _miniapp_field(fields: dict, *keys: str) -> str:
    """只取卡面短文本，跳过命令、定位信息和嵌入的结构化数据。"""
    for key in keys:
        value = fields.get(key)
        if not isinstance(value, str):
            continue
        clean = _field(" ".join(value.split()), 120)
        if not clean:
            continue
        text = unicodedata.normalize("NFKC", clean)
        if not _MINIAPP_PRIVATE.search(text) and not _MINIAPP_NON_TEXT.search(text):
            return clean.translate(_CARD_TRANSLATION)
    return ""


def _miniapp_web_url(url: str) -> str:
    """只登记能原样绑定到公开网页入口的跳转。实际打开时再校验 DNS 和重定向。"""
    from ling.capabilities.web_read import _DOMAIN, _LOCAL_SUFFIXES, _checked_url

    if "#" in url or not CHAT_HTTP_URL.fullmatch(url) or url.endswith((".", ",", ";", "!")):
        return ""
    try:
        checked = _checked_url(url)
    except ValueError:
        return ""
    host = checked.raw_host.decode("ascii")
    if (
        len(host) > 253 or not _DOMAIN.fullmatch(host)
        or host.endswith((*_LOCAL_SUFFIXES, ".invalid", ".lan"))
    ):
        return ""
    if host in {"q.qq.com", "miniapp.qq.com"} or host.endswith((".q.qq.com", ".miniapp.qq.com")):
        return ""
    if _MINIAPP_PRIVATE.search(checked.path.removeprefix("/")):
        return ""
    return url


_CARD_TRANSLATION = str.maketrans("/《》[]", "／〈〉［］")


def _append_sticker_ref(result: ParsedMessage, data: dict) -> None:
    ref = str(data.get("url") or data.get("file") or "")
    if not ref.startswith(("https://", "http://")):
        emoji_id = str(data.get("emoji_id") or "").lower()
        if not re.fullmatch(r"[a-f0-9]{32}", emoji_id):
            return
        ref = f"https://gxh.vip.qq.com/club/item/parcel/item/{emoji_id[:2]}/{emoji_id}/raw300.gif"
    if media_ref_is_valid(ref):
        result.sticker_refs.append(ref)


def _card_field(fields: dict, *keys: str) -> str:
    for key in keys:
        value = fields.get(key)
        if isinstance(value, str) and (cleaned := " ".join(value.split())):
            return cleaned[:120].translate(_CARD_TRANSLATION)
    return ""


def _format_card(label: str, title: str, author: str, summary: str, *, url: str = "") -> str:
    details = dict.fromkeys(value for value in (author, summary) if value and value != title)
    parts = [f"{label}《{title}》" if title else label, *details]
    if url:
        parts.append(url)
    return f"[{' '.join(parts)}]"


def _append_text(result: ParsedMessage, text: str) -> None:
    if not text:
        return
    result.text += text
    result.display_text += text


def build_text_segments(text: str) -> list[dict]:
    """构造发送用的消息段。

    统一用数组格式 + 单 text 段：即使用户文本里含 ``[CQ:`` 也不会被
    当成 CQ 码解析（字符串格式才会解析）。
    """
    return [{"type": "text", "data": {"text": text}}]


def build_media_segments(text: str, media_refs: list[str] | None = None) -> list[dict]:
    """构造带媒体的消息段：文本 + 若干 image 段。

    为什么必须改这里而不是只发文本：``OutboundMessage.media_refs`` 早就存在，
    但 ``send`` 一直只发 ``build_text_segments(text)``——媒体被**静默丢弃**，
    而投递仍然拿到回执、被记成"已送达"。这是本项目最不能容忍的那类错误：
    没有真实结果却留下成功记录。

    文本为空时只发媒体段，不塞空 text 段（部分实现会因此报错）。

    .. warning::

       **这里只发 ``image`` 段**。语音条不能走这里——它会被当成一张
       （打不开的）图片发出去，而本地回执仍然是 ``delivered``。语音走
       ``connectors/onebot/voice.py`` 的 ``voice_segment()``，由
       ``build_outbound_segments(voice_segments=...)`` 拼进同一条消息。
    """
    segments: list[dict] = []
    if text:
        segments.append({"type": "text", "data": {"text": text}})
    for ref in media_refs or []:
        if not ref:
            continue
        segments.append({"type": "image", "data": {"file": ref}})
    if not segments:
        segments.append({"type": "text", "data": {"text": ""}})
    return segments


def window_ref_for(*, is_group: bool, target_id: str, instance_id: str) -> str:
    """渠道窗口标识。

    群聊窗口只由「群号」决定，**不含发言人**——同一个群必须是一个共享会话，
    否则每个成员各看到一个窗口，角色就永远看不到完整群聊语境
    （这是能否"看气氛、决定该不该接话"的前提）。
    """
    kind = "group" if is_group else "private"
    return f"{instance_id}:{kind}:{target_id}"


__all__ = [
    "ParsedMessage",
    "build_media_segments",
    "build_text_segments",
    "media_segment_label",
    "parse_message",
    "window_ref_for",
]


def build_outbound_segments(
    text: str,
    media_refs: list[str] | None = None,
    mention_ids: list[str] | None = None,
    reply_to: str | None = None,
    voice_segments: list[dict] | None = None,
) -> list[dict]:
    """构造外发消息段：@ + 文本 + 图片 + 语音。

    ## 为什么要 @ 段

    群里同时有好几个人说话时，"回你"这三个字谁也听不懂是对谁说的。
    真人会用 @ 消歧——这不是礼貌，是**可理解性**。

    ## 为什么用数组格式而不是拼 CQ 码

    数组格式里 `at` 是独立段，`text` 段的内容不会被当成 CQ 码解析。
    拼字符串的话，用户文本里恰好出现 `[CQ:at,qq=...]` 就会被平台执行——
    那是一条注入路径。

    ## 顺序

    @ 在前、文本在中、媒体在后。人也是这样发的：先点名，再说事。
    语音排在图片**之后**：QQ 客户端把语音条渲染成一条独立的播放控件，
    放最后才不会把正文挤到控件下面。

    ## ``media_refs`` 里为什么不能放语音

    ``media_refs`` 是 ``list[str]``，**没有类型信息**。从这里构造的每一段
    都是 ``image``——把语音的 file 值塞进来，用户收到的是一张打不开的图，
    而本地回执仍然是 ``delivered``。语音必须由调用方用
    ``voice.build_voice_segments()`` 显式构造成 ``record`` 段后经
    ``voice_segments`` 传进来（见 ``connectors/onebot/voice.py`` 的说明）。
    """
    segments: list[dict] = []
    # 引用段必须在最前：平台的 reply 语义是"这条消息引用了 X"
    if reply_to:
        segments.append({"type": "reply", "data": {"id": str(reply_to)}})
    for account in mention_ids or []:
        target = (account or "").strip()
        if not target:
            continue
        segments.append({"type": "at", "data": {"qq": target}})
    if segments:
        # @ 之后垫一个空格，否则在客户端里会跟正文黏在一起
        segments.append({"type": "text", "data": {"text": " "}})
    # Voice-only messages must stay a single record segment. The media helper
    # intentionally inserts an empty text segment for an otherwise empty message.
    if text or media_refs or not voice_segments:
        segments.extend(build_media_segments(text, media_refs))
    for segment in voice_segments or []:
        # 只接受已经构造成 record 的段：任何别的类型到这里都是上游搞错了，
        # 静默放过就会变成"图片版的语音"。
        if str(segment.get("type") or "") != "record":
            raise ValueError(f"voice_segments 只接受 record 段，收到 {segment.get('type')!r}")
        segments.append(segment)
    return segments


def typed_image_ref(ref: str, *, allowed_hosts: frozenset[str]) -> str:
    """Translate caller-owned bytes, a QQ CDN reference or a native file id, but not a local path."""
    import base64
    import binascii
    from urllib.parse import urlparse

    from connectors.media_url import host_allowed, port_is_standard

    from ling.ports.channel import ChannelError, ChannelErrorKind

    error = ChannelError(ChannelErrorKind.unsupported, "OneBot 图片引用不是受支持的内联图片或可信平台引用")
    inline = None
    if ref.startswith("base64://"):
        inline = ref[9:]
    elif ref.startswith(("data:image/png;base64,", "data:image/jpeg;base64,")):
        inline = ref.split(",", 1)[1]
    if inline is not None:
        try:
            data = base64.b64decode(inline, validate=True)
        except (ValueError, binascii.Error) as exc:
            raise error from exc
        if not data.startswith((b"\x89PNG\r\n\x1a\n", b"\xff\xd8\xff", b"GIF87a", b"GIF89a")):
            raise error
        return "base64://" + inline
    if ref.startswith("https://"):
        try:
            parsed = urlparse(ref)
            if (not parsed.username and not parsed.password and not parsed.fragment
                    and host_allowed(parsed.hostname or "", allowed_hosts) and port_is_standard(parsed)):
                return ref
        except ValueError:
            pass
    if re.fullmatch(r"(?i)[a-f0-9]{32}\.(?:jpg|jpeg|png|gif|image)", ref):
        return ref
    raise error
