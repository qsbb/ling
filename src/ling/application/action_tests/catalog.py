"""Owner actions. Choices are rebuilt at submission, never trusted from a browser."""

from __future__ import annotations

import hashlib
from dataclasses import asdict, dataclass

from sqlalchemy import exists, select

from ling.infra.db import session_scope
from ling.infra.memory_privacy import active_message, open_purge_exists
from ling.infra.models import (
    Message,
    SessionPolicyRow,
    Window,
    utcnow,
)
from ling.kernel.scheduled_contact import _eligible, _owned, _recipient

PHRASE = "雨停了，我们出去走走吧。"
CONTACT = "自己想现在立刻联系一下 ta"
SEND = "将进入真实对话，可能调用工具并向选定会话发消息，产生费用和会话记录。"
LIFE = "会推进当前独处活动，可能联网、产生费用或保存作品。"
MEDIA = "测试会调用当前模型，可能产生费用。"
CHAT = {"contact", "web", "knowledge", "memory"}
MATERIALS = {"audio": "asr", "image": "vision", "video": "video"}
FEATURES = [
    (
        "contact",
        "联系与表达",
        "主动联系",
        CONTACT,
        "向选定的私聊主动发起对话，核对消息和回执。",
        SEND,
    ),
    ("tts", "联系与表达", "语音合成", PHRASE, "使用当前音色合成短句并试听，不发送到会话。", ""),
    (
        "save_work",
        "创作与作品",
        "文字创作",
        "自己想现在写一篇短文并保存",
        "使用当前活动和角色的专属作品区。",
        LIFE,
    ),
    (
        "creative_draft",
        "创作与作品",
        "创作画稿",
        "自己想现在画一张画，先写下构思和配文",
        "保存画面描述与配文。",
        LIFE,
    ),
    (
        "open_work",
        "创作与作品",
        "重读旧作",
        "自己想现在打开自己的旧作读一读",
        "由角色选择已有作品。",
        LIFE,
    ),
    ("image", "创作与作品", "图片生成", "", "自主生成图片", ""),
    (
        "web",
        "检索与阅读",
        "网页搜索",
        "自己想现在上网查一下对方提到的事",
        "结合最近的来信检索并回复。",
        SEND,
    ),
    (
        "public_search",
        "检索与阅读",
        "独处搜索",
        "自己想现在上网查点感兴趣的资料",
        "使用独处活动允许的公开来源。",
        LIFE,
    ),
    (
        "public_open",
        "检索与阅读",
        "读取网页",
        "自己想现在打开刚才查到的网页继续读",
        "从当前活动可读的结果中选择。",
        LIFE,
    ),
    (
        "knowledge",
        "检索与阅读",
        "知识库检索",
        "自己想现在查一下知识库再回复",
        "按当前会话的资料权限核对最近的来信。",
        SEND,
    ),
    (
        "memory",
        "检索与阅读",
        "记忆核对",
        "自己想现在核对一下记忆里的原话再回复",
        "结合最近的来信核对记忆来源。",
        SEND,
    ),
    (
        "asr",
        "媒体理解",
        "语音识别",
        "",
        "使用内置语音「你好」。" + MEDIA,
        "",
    ),
    (
        "vision",
        "媒体理解",
        "图片理解",
        "",
        "使用内置图片。" + MEDIA,
        "",
    ),
    (
        "video",
        "媒体理解",
        "视频理解",
        "",
        "使用内置短视频。" + MEDIA,
        "",
    ),
]
INTENTS = {row[0]: row[3] for row in FEATURES}


@dataclass(frozen=True)
class Target:
    id: str
    label: str
    platform: str
    account: str
    window: str
    subject: str
    source: str = ""

    def public(self):
        return {
            k: v for k, v in asdict(self).items() if k in {"id", "label", "platform", "account"}
        }


def key(*parts):
    return hashlib.sha256(repr(parts).encode()).hexdigest()


def visible_windows(actor):
    return (
        Window.actor_id == actor,
        Window.recovery_owner_subject_id.is_(None),
        Window.archived.is_(False),
        ~open_purge_exists(Window.subject_id),
        ~exists().where(
            SessionPolicyRow.subject_id == Window.subject_id, SessionPolicyRow.mode == "sealed"
        ),
    )


async def latest(db, window):
    return await db.scalar(
        select(Message)
        .where(
            Message.window_id == window.id,
            Message.role == "user",
            Message.sender_subject_id == window.subject_id,
            Message.text != "",
            active_message(),
        )
        .order_by(Message.sequence.desc())
        .limit(1)
    )


async def targets(settings, feature=None):
    actor = settings.actor_id
    choices: dict[str, list[Target]] = {k: [] for k in CHAT}
    async with session_scope() as db:
        if not feature or feature in CHAT:
            matches = await db.execute(
                _eligible(actor, utcnow())
                .where(Window.recovery_owner_subject_id.is_(None))
                .order_by(Window.last_message_at.desc().nulls_last())
            )
            for window, person, grant, policy in matches:
                if not await _owned(db, window):
                    continue
                instance = window.trusted_instance_key
                if window.channel != "web" and (not instance or not window.platform_reference):
                    continue
                recipient = _recipient(window, person, grant, policy)
                account = "Web" if not instance else f"{instance[0]} · {instance[1]}"
                if window.platform_account_ref:
                    account += " · " + window.platform_account_ref
                platform = "Web" if window.channel == "web" else "QQ"
                label = f"{window.title} · {window.id[-8:]}"
                token = key(actor, recipient, window.persona_id)
                common = (platform, account, window.id, person.id)
                choices["contact"].append(Target(token, label, *common))
                if feature == "contact":
                    continue
                message = await latest(db, window)
                if message and not message.text.lstrip().startswith("/"):
                    question = Target(
                        key(token, message.id, message.text),
                        label + " · " + message.text[:46],
                        *common,
                        source=message.id,
                    )
                    for item in CHAT - {"contact"}:
                        choices[item].append(question)
    return choices


async def catalog(settings, config):
    from ling.domains.media.routing import use_dialogue_original

    from .life import activity_issues

    choices = await targets(settings)
    blocked = await activity_issues(settings)
    effective = await config.effective()
    items = []
    for feature, group, name, intent, description, warning in FEATURES:
        item: dict[str, str | list[dict[str, str]]] = dict(
            id=feature,
            group=group,
            name=name,
            intent=intent,
            description=description,
            warning=warning,
        )
        if feature in {"vision", "video"} and use_dialogue_original(
            effective, "image" if feature == "vision" else "video"
        ):
            item["description"] = description.replace("当前模型", "Web 普通对话模型直接读取原件")
        if feature in blocked:
            item["blocked"] = blocked[feature]
        if feature == "image":
            item["blocked"] = "当前自主创作只能保存画稿，尚未接入自主生图。"
        if feature in choices:
            item["choices"] = [x.public() for x in choices[feature]]
            item["input"] = "目标会话" if feature == "contact" else "会话与最近来信"
        items.append(item)
    return {"items": items}
