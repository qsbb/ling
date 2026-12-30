"""模型端口（port）。领域与内核只依赖这里的协议，不依赖任何供应商 SDK。

关键约束（设计文档 §8）：
- 一次轮次固定一个 config revision 与一个 model target。
- 流式失败要保留已交付部分，不能用新模型重放已执行的工具。
- 供应商密钥只在服务端；这里只接收已解密的内存字符串。
"""

from __future__ import annotations

import json
from collections.abc import AsyncIterator
from contextvars import ContextVar
from dataclasses import dataclass, field
from enum import StrEnum
from typing import Any, Literal, Protocol, runtime_checkable

DEFAULT_FIRST_RESPONSE_SECONDS = 60.0
DEFAULT_MODEL_TIMEOUT_SECONDS = 120.0


class ProviderKind(StrEnum):
    fake = "fake"
    openai_compatible = "openai_compatible"
    # Anthropic 原生 Messages API（``/v1/messages``）。与 OpenAI 兼容接口
    # 的差别不只是路径：请求体、SSE 事件名、system 的位置、图片编码都不同，
    # 所以必须是一个独立适配器，而不是给兼容接口换个 base_url 就能顶替。
    anthropic = "anthropic"
    # OpenAI 的 Responses API（``/v1/responses``）。同样不是 /chat/completions
    # 的别名：事件流、输入结构、用量字段都不同。
    chat_responses = "chat_responses"
    local = "local"
    # ---------------------------------------------------- 非对话能力
    #
    # 这两个**不是** chat 协议的别名，也不是"给兼容接口换个 base_url"：
    # 请求体与返回结构完全不同（见 `models/cloudflare_embedding.py` 与
    # `models/siliconflow_rerank.py` 的模块注释）。放进同一个下拉里，
    # 用户会选出"发布成功、调用必失败"的组合，所以它们各自带**能力标记**，
    # 由绑定按能力过滤（见 `PROVIDER_CAPABILITIES`）。
    cloudflare_embedding = "cloudflare_embedding"
    siliconflow_rerank = "siliconflow_rerank"
    openai_embedding = "openai_embedding"
    openai_rerank = "openai_rerank"
    siliconflow_asr = "siliconflow_asr"
    dashscope_asr = "dashscope_asr"
    dashscope_call = "dashscope_call"
    # ---------------------------------------------------- 语音合成（TTS）
    #
    # 三家**真实厂商**，各自一套 wire 协议，不能靠换 base_url 顶替：
    #
    # - ``minimax_tts``：MiniMax 专用 TTS 端点，JSON 进、hex 音频出。
    #   用户口语里叫「mimotts」，那只是叫法，不是另一个供应商。
    # - ``fish_audio``：FishAudio 专用端点，JSON 进、二进制音频出，
    #   音色用 reference_id，模型名走 header。
    # - ``mimo_chat`` / ``mimo_tts``：小米 MiMo，**同一个厂商、同一个
    #   base_url（``https://api.xiaomimimo.com/v1``），但拆成两个 kind**。
    #   理由见下方长注释——这是本模块最容易被误解的一处。
    minimax_tts = "minimax_tts"
    fishaudio_tts = "fishaudio_tts"
    """FishAudio。**对外稳定值用 `fishaudio_tts`**（§17.2 定名）。

    曾经写成 `fish_audio`，与**文件名** `models/fish_audio.py` 同形，但
    "文件名不必为此改名"，对外配置值统一成 `fishaudio_tts`。旧的
    `fish_audio` 保留在 `LEGACY_PROVIDER_KIND_ALIASES` 里做读取兼容——
    **不能同时发布两个同义 kind**，那会让设置页出现两个都能选、
    配出来行为一样的条目。
    """
    # MiMo 走的是 ``chat/completions``，不是专用 TTS 端点。所以它天然能
    # 同时承担「对话」和「合成」两种角色——但**绝不允许一个 kind 同时声明
    # 两种能力**。
    #
    # 为什么必须拆：`PROVIDER_CAPABILITIES` 是绑定校验的**唯一**能力闸
    # （`kind_supports_profile` 只看它）。若 `mimo` 同时持 `{chat, tts}`，
    # 那么 `speech.tts` 绑到它就会通过校验、`dialogue.fast` 绑到它也会通过，
    # 「把 TTS 供应商塞进聊天槽位」这类错配就再也拦不住——fail-closed 原则
    # 直接作废。能力表能表达的是"这个 kind 能服务哪些角色"，而"同一个人
    # 既能聊天又能合成"是**配置层面**的事实，应该用两个 provider 条目表达，
    # 不是一个 kind 带两个能力。
    #
    # 所以：用户在设置里加两条 provider，`base_url` 相同、`kind` 不同。
    # 好处是两类流量的密钥、健康状态、计费计量天然分开，也不会有人在聊天时
    # 误触发合成或反之。代价只是用户要多配一条——比"错绑拦不住"便宜得多。
    mimo_chat = "mimo_chat"
    mimo_tts = "mimo_tts"


class ModelCapability(StrEnum):
    """模型角色**需要**什么能力，也是供应商**提供**什么能力。

    一个 kind 声明一组能力，一个角色声明需要一种；设置页用
    `capabilities(kind) ⊇ {role.capability}` 过滤下拉，服务端用同一条
    判据拦住调不通的绑定（`settings/service.py::validate_payload`）。

    为什么要这层而不是"按 kind 手写 if"：kind 与角色的对应关系一旦散落
    在界面、校验、装配三处，加一个供应商就要改三处，漏一处就是静默错配。

    语音合成与文件识别通过各自适配器声明能力，由对应的语音工厂装配。
    """

    chat = "chat"
    embed = "embed"
    rerank = "rerank"
    tts = "tts"
    voice_call = "voice_call"
    asr = "asr"


# 每个供应商 kind 提供哪些能力。**必须穷举** ProviderKind 的每个成员：
# 漏一个就等于那个 kind 不提供任何能力（`provider_capabilities` 返回空集，
# 任何角色绑上去都会被校验拦下），是失败关闭的方向，不是静默放行。
PROVIDER_CAPABILITIES: dict[ProviderKind, frozenset[ModelCapability]] = {
    ProviderKind.fake: frozenset({ModelCapability.chat}),
    # 原生工具调用**不是**这张表里的一项能力，**故意的**。
    #
    # `ModelCapability` 是"角色 ↔ 供应商 kind"的绑定闸，它的成员会出现在
    # 设置页文案里（`settings/service.py` 那句"同时启用了 N 家 X 能力的
    # 供应商"），加一项就是给用户界面加一个概念。而"这家支不支持工具"是
    # **同一个 kind 内部逐端点不同**的事实：有的兼容端点认 `tools`，有的把
    # 字段丢掉还返回 200。用它做绑定闸，结果是"绑不上"，而真实需求是
    # "绑得上、只是这一轮没有工具"。
    #
    # 所以工具能力走两条更窄的通道：
    # - `ADAPTER_NATIVE_TOOLS_KINDS`：**本仓库适配器**实现了编解码的 kind；
    # - `provider_native_tools_support()`：本地适配器的编解码能力（不是上游证明）。
    ProviderKind.openai_compatible: frozenset({ModelCapability.chat}),
    ProviderKind.anthropic: frozenset({ModelCapability.chat}),
    ProviderKind.chat_responses: frozenset({ModelCapability.chat}),
    ProviderKind.local: frozenset({ModelCapability.chat}),
    ProviderKind.cloudflare_embedding: frozenset({ModelCapability.embed}),
    ProviderKind.siliconflow_rerank: frozenset({ModelCapability.rerank}),
    ProviderKind.openai_embedding: frozenset({ModelCapability.embed}),
    ProviderKind.openai_rerank: frozenset({ModelCapability.rerank}),
    ProviderKind.siliconflow_asr: frozenset({ModelCapability.asr}),
    ProviderKind.dashscope_asr: frozenset({ModelCapability.asr}),
    # 只用于通话，不能用文件识别、语音条或普通聊天模型入口绕过授权。
    ProviderKind.dashscope_call: frozenset({ModelCapability.voice_call}),
    # 三家 TTS：能力都**只有** tts。一个 kind 声明两种能力会破坏绑定闸门
    # （见 `ProviderKind.mimo_chat` 的长注释）。
    ProviderKind.minimax_tts: frozenset({ModelCapability.tts}),
    ProviderKind.fishaudio_tts: frozenset({ModelCapability.tts}),
    ProviderKind.mimo_chat: frozenset({ModelCapability.chat}),
    ProviderKind.mimo_tts: frozenset({ModelCapability.tts}),
}

# 加 kind 时最容易犯的错是**忘了在上一张表里登记**。忘了的后果不是报错，
# 而是那个 kind 在设置页里静默不可选、绑上去只说"不支持"——很难查。
# 所以在导入时就断言穷举，让漏登记变成启动即崩的硬错误。
_missing_kinds = set(ProviderKind) - set(PROVIDER_CAPABILITIES)
if _missing_kinds:  # pragma: no cover - 只有在改漏时才触发
    raise RuntimeError(
        "PROVIDER_CAPABILITIES 漏登记了这些 ProviderKind："
        f"{sorted(k.value for k in _missing_kinds)}"
    )
del _missing_kinds


# 已经发出去过、后来改了名的 kind 值 → 现在的规范值。
#
# 为什么需要：`ProviderKind` 的取值是**公开契约**，会存进用户已有的配置
# revision 里。直接改名会让老配置在读取时变成"未知供应商类型"——
# 而那些配置本来是能用的。所以改名必须走别名，不能硬切。
#
# 为什么不能同时**发布**两个同义 kind：设置页会出现两个都能选、配出来行为
# 完全一样的条目，用户无法判断该选哪个。别名只用于**读取**，写入一律规范值。
LEGACY_PROVIDER_KIND_ALIASES: dict[str, str] = {
    # FishAudio 定名前用过 `fish_audio`（与文件名同形）。§17.2 统一成
    # `fishaudio_tts`，旧值保留为读取别名。
    "fish_audio": ProviderKind.fishaudio_tts.value,
}


def normalize_provider_kind(kind: str) -> str:
    """把可能的历史 kind 值规范成当前值。未知值原样返回（由调用方判失败）。

    **写入路径必须先过这个函数**，否则用户改一下老供应商就会把别名值
    又存回配置里，别名永远收不干净。
    """
    return LEGACY_PROVIDER_KIND_ALIASES.get(kind, kind)


# ---------------------------------------------------------------- 默认槽位
#
# 五个「默认模型」槽位：用户先给五件**常做的事**各挑一个模型，再决定每个
# 职责要不要单独指定。没单独指定的职责就跟着自己那个槽位走。
#
# 为什么不合并成一个"默认模型"：五件事对模型的要求真的不同——回消息要快，
# 看图片/看视频必须有对应的多模态能力，写东西值得用贵的。合成一个就得在
# 快与好之间二选一，而用户明明可以两个都要。
class ProviderSlot(StrEnum):
    """默认槽位的稳定键。**已发布的契约**：不要改成中文，也不要换拼写。"""

    fast = "fast"
    creation = "creation"
    vision = "vision"
    # 「看视频」与「识图」是两个槽位，不是同一个：
    # 同一个 kind 下既有"只认图片"的模型，也有能看视频的模型；动画（GIF/动图）
    # 走识图槽位还能凑合，真正的视频只有多模态视频模型才看得懂。合成一个
    # 槽位就必须在"看得清图片"和"看得懂视频"之间二选一。
    video = "video"
    daily = "daily"


@dataclass(frozen=True)
class TextRole:
    """可分配的文本职责。固定跟随与旧配置缺省借用有不同的授权边界。"""

    profile: str
    slot: ProviderSlot | None = None
    follows: str | None = None
    legacy_borrow: str | None = None
    allow_default: bool = True


# 视觉和视频也走 chat 协议，但不能跟随通用文本模型。群聊与行动判断之间
# 有条件的跟随由 EffectiveConfig 根据已发布的绑定解析，保留原日常槽位。
TEXT_ROLE_SPECS = (
    TextRole("dialogue.fast", slot=ProviderSlot.fast),
    TextRole("dialogue.group", slot=ProviderSlot.daily, legacy_borrow="dialogue.fast"),
    # 提炼是异步任务，沿用创作槽位。旧配置未分配时仍可借用日常对话。
    TextRole("memory.extract", slot=ProviderSlot.creation, legacy_borrow="dialogue.fast"),
    TextRole("life.plan", follows="memory.extract"),
    TextRole("life.action", follows="dialogue.fast"),
    TextRole("reflection", follows="memory.extract", allow_default=False),
)


# 角色 → 它需要的能力。键必须与 `contracts/v1.ModelRole` 的取值一致
# （`tests/unit/test_provider_capabilities.py` 盯着这一点）。
#
# 没有列进来的角色（planning / moderation.advisory /
# realtime.voice）意味着**服务端不对它们做能力约束**：它们既不在可绑清单里，
# 也没有任何代码请求，给它们编一个能力只会凭空多一条假规则。
PROFILE_CAPABILITIES: dict[str, ModelCapability] = {
    **{role.profile: ModelCapability.chat for role in TEXT_ROLE_SPECS},
    "dialogue.deep": ModelCapability.chat,
    "perception.vision": ModelCapability.chat,
    # 看视频要的也是 ``chat``，**故意不新增 ``video`` 能力**。
    #
    # 理由：能力表是"供应商 kind 能不能服务这个角色"的唯一判据，而现有
    # 对话 kind 的能力集里没有、也不该凭空出现 ``video``。新增一个没人能
    # 提供的能力，等于把这一项变成"所有供应商都不匹配"——用户看到一张永远
    # 红的槽位卡，绑谁都说"这家不支持"，而实际上能不能看懂视频取决于
    # **具体模型**（同一个 kind 下既有纯文本模型也有多模态模型），
    # 不是取决于 kind。所以能力这里只表达"它走的是 chat 协议"，
    # "这个模型看不看得懂视频"由 SLOT_HINTS 说清楚，交给用户选。
    "perception.video": ModelCapability.chat,
    "memory.embed": ModelCapability.embed,
    "memory.rerank": ModelCapability.rerank,
    # 语音职责分别由合成和识别适配器提供。
    "speech.tts": ModelCapability.tts,
    "speech.asr": ModelCapability.asr,
}


def provider_capabilities(kind: str) -> frozenset[ModelCapability]:
    """某个 kind 提供的能力。未知 kind → **空集**（失败关闭）。

    先过 `normalize_provider_kind`：老配置里可能还存着历史 kind 值，
    它们绑定时仍应正常匹配，否则用户升级后原本能用的绑定会突然"不支持"。
    """
    try:
        return PROVIDER_CAPABILITIES[ProviderKind(normalize_provider_kind(kind))]
    except ValueError:
        return frozenset()


def required_capability(profile: str) -> ModelCapability | None:
    """某个角色需要的能力；没声明约束的角色返回 None。"""
    return PROFILE_CAPABILITIES.get(profile)


def kind_supports_profile(kind: str, profile: str) -> bool:
    """这个 kind 能不能服务这个角色。没有能力要求的角色一律放行。"""
    need = required_capability(profile)
    if need is None:
        return True
    return need in provider_capabilities(kind)


# 哪些**角色**在本仓库的编排里能接到原生工具框架（`kernel/turn.py` 的同轮
# 工具回路只挂在主对话链路上）。
#
# 这是一张**白名单**，不是"所有对话角色都行"：看视频、记忆提炼这些角色有自己的
# 生成循环（`_follow_up_after_watch` / `worker` 的异步任务），本期没有接工具回路；
# 给它们声明 `native_tools` 会让"这一轮工具标为可用"变成一句空话。
NATIVE_TOOLS_PROFILES: frozenset[str] = frozenset(
    {
        "dialogue.fast",
        "dialogue.deep",
        "dialogue.group",
    }
)


def profile_supports_native_tools(profile: str) -> bool:
    """这个角色有没有接同轮工具回路（本仓库事实，不是供应商能力）。"""
    return profile in NATIVE_TOOLS_PROFILES


#: **本仓库适配器**实现了原生工具编解码的 kind。
#:
#: ``openai_compatible`` 与 ``local`` 共用 Chat Completions 编解码，
#: 发送 ``tools`` / ``tool_choice`` 并解析流式 ``delta.tool_calls``。
#:
#: ``chat_responses`` 与 ``anthropic`` 各自使用原生的调用／回灌形状。
ADAPTER_NATIVE_TOOLS_KINDS: frozenset[str] = frozenset(
    {
        ProviderKind.openai_compatible.value,
        ProviderKind.local.value,
        ProviderKind.chat_responses.value,
        ProviderKind.anthropic.value,
    }
)


def kind_may_have_native_tools(kind: str) -> bool:
    """这个 kind 的**协议 + 本仓库适配器**有没有工具编解码能力。

    这是编码层声明，不证明端点会接受，也不是对某个账号或模型的授权。

    未知 kind → ``False``（失败关闭）。
    """
    try:
        normalized = normalize_provider_kind(kind)
    except (TypeError, ValueError):
        return False
    return normalized in ADAPTER_NATIVE_TOOLS_KINDS


def provider_native_tools_support(provider: object) -> bool:
    """这个**具体实例**声明了支持工具吗？

    读的是普通属性，缺省 ``False``（适配器没表态 = 不支持，方向是失败关闭）。
    属性与方法两种声明形状都接受。
    """
    if not kind_may_have_native_tools(str(getattr(provider, "kind", "") or "")):
        return False
    declared = getattr(provider, "supports_native_tools", False)
    if callable(declared):
        return bool(declared())
    return bool(declared)


# 展示顺序与**给人看的名字**。名字放服务端而不是前端，理由与
# `PROFILE_CAPABILITIES` 相同：同一个概念在界面、校验提示、错误文案里
# 出现三次，写在前端就会和服务端走散。前端只负责排版。
SLOT_ORDER: tuple[ProviderSlot, ...] = (
    ProviderSlot.fast,
    ProviderSlot.creation,
    ProviderSlot.vision,
    ProviderSlot.video,
    ProviderSlot.daily,
)

SLOT_LABELS: dict[ProviderSlot, str] = {
    ProviderSlot.fast: "快速",
    ProviderSlot.creation: "创作",
    ProviderSlot.vision: "识图",
    ProviderSlot.video: "视频",
    ProviderSlot.daily: "日常",
}

# 槽位名旁边的半句话。**要说清"它能干什么"而不是"它是什么"**：
# 「快速」与「日常」只差两个字，不解释的话用户分不出主对话该放哪个。
SLOT_HINTS: dict[ProviderSlot, str] = {
    ProviderSlot.fast: "用于日常对话。行动判断默认跟随日常对话",
    ProviderSlot.creation: "用于记忆提炼。日程安排默认跟随记忆提炼",
    ProviderSlot.vision: "可选。不配时，原图直接交给当前对话模型；单独配置则用它读图。",
    ProviderSlot.video: "可选。不配时，原视频直接交给当前对话模型；需要能看懂视频的模型和接口。",
    ProviderSlot.daily: "判断要不要参与群聊、接哪句话。群聊正文由日常对话生成",
}


# 角色 → 它跟随哪个默认槽位。**没有默认值的角色不要出现在这张表里**：
# 生活职责跟随另一个职责。嵌入、重排等需要单独指定。
#
# 键必须与 `contracts/v1.ModelRole` 的取值一致
# （`tests/unit/test_default_slots.py` 盯着这一点）。
PROFILE_SLOTS: dict[str, ProviderSlot] = {
    **{role.profile: role.slot for role in TEXT_ROLE_SPECS if role.slot is not None},
    "perception.vision": ProviderSlot.vision,
    # 视频证据（kind=video）跟「视频」槽位。**注意**：媒体描述链路没有按 kind
    # 自动切职责（用户要求"她想看才看"，不逐条自动读），接线时由调用方显式
    # 指定 `VIDEO_PROFILE`。不跟「识图」走：用户可能只想给图片配一个便宜的
    # 视觉模型，看视频要另找能读多帧的模型——合成一个槽位就没法分别满足。
    "perception.video": ProviderSlot.video,
}


def slot_for_profile(profile: str) -> ProviderSlot | None:
    """这个角色跟随哪个槽位；没有默认槽位的角色返回 None。"""
    return PROFILE_SLOTS.get(profile)


@dataclass(frozen=True)
class ImagePart:
    """一张图。``url`` 是 https 地址或 data URL（base64）。

    为什么不用 bytes：不同 provider 接受的形式不同（有的只收公网 URL，
    有的收 data URL），转换责任放在构造这一侧，端口只负责传递。
    用 ``from_bytes`` 从原始字节造 data URL，调用方不必自己拼格式。
    """

    url: str
    mime_type: str | None = None

    @classmethod
    def from_bytes(cls, data: bytes, mime_type: str = "image/jpeg") -> ImagePart:
        import base64

        encoded = base64.b64encode(data).decode("ascii")
        return cls(url=f"data:{mime_type};base64,{encoded}", mime_type=mime_type)


@dataclass(frozen=True)
class VideoPart:
    """一段视频（原生视频输入模式用）。

    与 ``ImagePart`` 同一个理由：端口只传递平台无关的引用（https 或 data URL），
    具体怎么塞进请求由适配器决定。

    支不支持原视频取决于协议和模型。不要把视频当文本，也不要丢掉后假装看过。
    """

    url: str
    mime_type: str | None = None

    @classmethod
    def from_bytes(cls, data: bytes, mime_type: str = "video/mp4") -> VideoPart:
        import base64

        encoded = base64.b64encode(data).decode("ascii")
        return cls(url=f"data:{mime_type};base64,{encoded}", mime_type=mime_type)


@dataclass(frozen=True)
class SystemSection:
    """编译时已分好的完整段落。priority 越小越先舍弃，None 必须保留。"""

    start: int
    end: int
    priority: int | None
    lane: str = ""


@dataclass(frozen=True)
class SystemLayout:
    """仅进程内使用，内容被后续脱敏或重写时，原段落位置失效。"""

    content_sha256: str
    sections: tuple[SystemSection, ...]


@dataclass(frozen=True)
class ChatMessageIn:
    role: str  # system | user | assistant | tool
    content: str
    # 图像随消息一起送。空表示纯文本。
    # **不放进 content 里**：把 base64 塞进正文字符串会让日志、截断、
    # 字数预算全部失真，而且"这条消息有多长"变得没法算。
    images: tuple[ImagePart, ...] = ()
    # 视频同理，且**只有原生视频模式**才填。抽帧模式下视频被拆成
    # ``images`` 里的若干 JPEG，走的是原来那条路。
    videos: tuple[VideoPart, ...] = ()
    # ---------------------------------------------------- 原生工具回路
    #
    # ``role="assistant"`` 且模型提出了调用时：这里放**原样**的调用列表。
    # 回灌必须先回放这条消息，否则下一轮多出来的 ``role="tool"`` 消息找不到
    # 它在回应哪一条 assistant 消息（OpenAI 会 400）。
    #
    # ``role="tool"`` 时：``provider_call_id`` 必填、``content`` 是结果正文。
    # **只有 provider 的 ID 能出现在这里**——内部执行 ID 放进去是错的，
    # 见 `ToolCall` 的说明。
    tool_calls: tuple[ToolCall, ...] = ()
    provider_call_id: str | None = None
    system_layout: SystemLayout | None = field(default=None, repr=False, compare=False)

    # 仅供装配时按完整历史轮次腾出空间。空字符串表示没有轮次的独立历史气泡。
    history_turn: str | None = field(default=None, repr=False, compare=False)

    def is_tool_result(self) -> bool:
        """这条消息是不是一条工具结果（而不是普通对话）。"""
        return self.role == "tool"



def has_videos(messages: list[ChatMessageIn]) -> bool:
    return any(m.videos for m in messages)


@dataclass(frozen=True)
class ModelRequest:
    """一次模型调用的完整输入。"""

    model_id: str
    messages: list[ChatMessageIn]
    # ``None`` = **不发送**这个字段，让上游用自己的默认温度。
    #
    # 原来是固定 0.8：那时它是职责绑定里的可调项。现在温度不再是可配置项
    # （改它只影响措辞，不影响成本与能力，而各家默认值本来就是为对话调好的），
    # 所以默认**不发**，而不是继续发一个我们自己编的数字。
    temperature: float | None = None
    max_tokens: int | None = None
    # 追踪与复现：记录到 turn 上，便于审计“为什么这样说”
    profile: str = "dialogue.fast"
    config_revision: int = 0
    trace_id: str | None = None
    timeout_seconds: float = DEFAULT_MODEL_TIMEOUT_SECONDS
    first_response_seconds: float = DEFAULT_FIRST_RESPONSE_SECONDS
    # ---------------------------------------------------- 原生工具回路
    #
    # 空元组 = **不发** ``tools`` 字段（而不是发一个空数组）。有些兼容端点
    # 把 ``tools: []`` 当成"已启用工具模式"，于是开始要求 ``tool_choice``，
    # 或者干脆返回 400。默认不带工具，与改动前逐字节一致。
    tools: tuple[ToolDefinition, ...] = ()
    # ``auto`` / ``none`` / ``required``。``None`` = 不发这个字段。
    #
    # ``none`` 是**收尾步骤**用的：已经有过工具调用、但批次/时间预算用完时，
    # 必须让模型在不调用工具的情况下把已拿到的结果说清楚，而不是继续提新调用。
    tool_choice: str | None = None
    # 只认 ``False``（= 本次至多一个调用）。``None`` = 不发，由供应商默认。
    # 最小闭环先限单调用；``True`` 不是"允许并行"的保证，各家支持度不同。
    parallel_tool_calls: bool | None = None

    @property
    def has_media(self) -> bool:
        return any(msg.images or msg.videos for msg in self.messages)


def has_images(messages: list[ChatMessageIn]) -> bool:
    return any(m.images for m in messages)


class ModelErrorKind(StrEnum):
    unavailable = "provider_unavailable"
    timeout = "provider_timeout"
    error = "provider_error"
    # 必须与 error 不同的值。原先两者都是 "provider_error"，
    # 于是 `auth` 成了 `error` 的**别名**：
    #   ModelErrorKind.auth is ModelErrorKind.error  → True
    # 后果是 401（密钥无效/无权限）被当成通用 provider 错误，
    # 经 ErrorCode(kind.value) 映射后丢掉"鉴权失败"语义，
    # 用户拿不到"去检查密钥"这类可执行提示。
    auth = "unauthorized"
    missing_secret = "secret_missing"
    unsupported = "unsupported_capability"
    # 这一家供应商今天的 token 额度用完了。**必须与 error 分开**：
    # 它不是故障（换一家、等明天都能好），而"provider 出错"会让用户去
    # 检查密钥和地址，方向完全错。
    quota_exhausted = "quota_exhausted"


class ModelError(Exception):
    """provider 失败的确定性分类，内核据此给用户可执行的提示。"""

    def __init__(
        self,
        kind: ModelErrorKind,
        message: str,
        retriable: bool = True,
        *,
        http_status: int | None = None,
        diagnostic_code: str = "",
    ) -> None:
        super().__init__(message)
        self.diagnostic_code = diagnostic_code
        self.kind = kind
        self.message = message
        self.retriable = retriable
        self.http_status = http_status

    @property
    def transient_unavailability(self) -> bool:
        """临时断连或熔断。限流、额度查询失败、配置问题和超时各有自己的处理方式。"""
        return (self.kind is ModelErrorKind.unavailable and self.retriable
                and self.http_status is None and not self.diagnostic_code)

    @property
    def deadline_phase(self) -> Literal["first_response", "total"] | None:
        """仅标明路由实际触发的期限，供应商主动返回超时保持原始分类。"""
        if self.kind == ModelErrorKind.timeout:
            if self.diagnostic_code == "model_first_response_timeout":
                return "first_response"
            if self.diagnostic_code == "model_total_timeout":
                return "total"
        return None


def media_request_error(status: int | None = None) -> ModelError:
    """Provider errors may quote the original media or signed URLs. Never surface their body."""
    if status == 413:
        detail = "媒体请求超过供应商的大小限制"
    elif status in {400, 415, 422}:
        detail = "供应商未接受这次媒体请求，请检查文件格式及当前模型支持的输入类型"
    else:
        detail = "供应商处理媒体请求失败"
    return ModelError(
        ModelErrorKind.error,
        f"{detail}（HTTP {status}）" if status is not None else detail,
        retriable=status is not None and status >= 500,
        http_status=status,
    )


class ModelNotFoundError(ModelError):
    """The provider explicitly rejected the model ID (not merely an HTTP 404)."""

    safe_detail = "供应商找不到该模型，请检查模型 ID 和访问权限"

    def __init__(self) -> None:
        super().__init__(ModelErrorKind.error, self.safe_detail, retriable=False)


@dataclass(frozen=True)
class ToolDefinition:
    """一个可以被模型调用的工具（**与供应商无关**的定义）。

    ``parameters`` 是 JSON Schema 的 ``properties``+``required`` 那一层，
    不是完整 schema：适配器自己补 ``{"type": "object", ...}``。这样
    ``ToolSpec.input_schema`` 既能原样传给供应商，也不会因为这里多包一层
    ``type`` 出现 ``{"type":"object","type":"object"}``。

    ``strict`` 只有支持约束解码的供应商才认。**不能靠它证明参数安全**：
    它约束的是"形状对不对"，不是"这个 URL 该不该读 / 这个动作有没有被授权"。
    """

    name: str
    description: str = ""
    parameters: dict[str, Any] = field(default_factory=dict)
    strict: bool = False


@dataclass(frozen=True)
class ProviderToolReplay:
    """同一轮、同一模型目标回灌时需要的供应商原始上下文。

    适配器写入并读回；编排层只原样携带，不解析、不执行、不落库或外发。
    例如 Responses 的加密 reasoning item，或 Anthropic 的签名 thinking 块。
    """

    kind: ProviderKind
    provider_id: str
    model_id: str
    items: tuple[dict[str, Any], ...] = field(repr=False)


@dataclass(frozen=True)
class ToolCall:
    """模型提出的**一次**工具调用（供应商 wire 里的 ``tool_calls[i]``）。

    两套 ID 不是同一件事，**不能互相冒充**：

    - ``provider_call_id``（``id``）：供应商给的配对键。回灌时 ``role:"tool"``
      的 ``tool_call_id`` 必须用它，否则供应商看到的是"一个没有出处的工具结果"。
    - 内部执行 ID 由 ``ToolRegistry`` 自己生成（它是执行审计的键）。

    编排层保存两者的映射。用内部 ID 冒充 provider ID 的后果是**静默的**：
    OpenAI 会 400，而宽松的兼容端点会把这条结果当成"无主"丢弃——于是模型
    看不到任何结果，接着凭印象回答问题。这比报错危险得多。

    ``arguments`` 是供应商给的**原始 JSON 字符串**，不在这里解析：解析与
    校验属于编排层（它要知道某一次调用是因为参数坏掉而失败的，并且要为此
    生成一条明确的失败回执）。``raw_index`` 是流式分片里的 ``index``，
    只用于"同一批里乱序到达时按提出顺序排列"。
    """

    provider_call_id: str
    name: str
    arguments: str = ""
    raw_index: int = 0
    provider_replay: ProviderToolReplay | None = field(default=None, repr=False, compare=False)

    def parsed_arguments(self) -> dict[str, Any]:
        """解析参数。解析失败抛 ``ValueError``（带可读原因），不要静默成 ``{}``。

        ``{}`` 的语义是"这个工具确实不需要参数"，与"参数坏了"是两件相反的事：
        前者可以执行，后者必须生成失败回执。
        """
        raw = (self.arguments or "").strip()
        if not raw:
            return {}
        try:
            parsed = json.loads(raw)
        except json.JSONDecodeError as exc:
            raise ValueError(f"工具参数不是合法 JSON: {exc.msg}") from exc
        if not isinstance(parsed, dict):
            raise ValueError("工具参数必须是 JSON 对象")
        return parsed


TEXT_FINISH_REASONS = frozenset({"stop", "end_turn"})
OUTPUT_LIMIT_REASONS = frozenset({"length", "max_tokens", "max_output_tokens"})
INCOMPLETE_REASONS = OUTPUT_LIMIT_REASONS | {"content_filter", "incomplete"}


class ModelChunkKind(StrEnum):
    """``ModelChunk`` 的可选单调类型。

    **默认 ``content``**：这是为了让所有既有生产点/消费点（fake provider、
    三个适配器、路由、turn 主循环、补生成）一行都不用改，也为了让
    "不认识 ``kind`` 的旧消费者"看到的行为与改动前完全一致。

    真正的区分不能只看 ``kind``：一个只带 ``done=True`` 的收尾帧也是
    ``content``。判断"这一帧是不是工具事件"要用 ``ModelChunk.is_tool_event()``。
    """

    content = "content"
    tool_call = "tool_call"


@dataclass
class ModelChunk:
    """流式增量。

    三种语义**不能混**（混了会静默丢数据）：

    1. ``delta``：可见文本。
    2. ``done``：这一步结束（``finish_reason`` 在收尾帧上）。
    3. 工具事件：``tool_call``（一次调用开始，带 id/name）与
       ``tool_arguments_delta``（参数分片，按 provider_call_id 累积）。

    为什么要把工具事件做成**独立的类型化字段**而不是往 ``delta`` 里塞一段
    文本：``delta`` 会原样累积进 ``delivered`` 并被流式外发。把一个
    ``{"id": "call_A", ...}`` 塞进去，用户会先看到 JSON 再看到它消失。

    ``tool_call_complete=True`` 表示这个 provider_call_id 的参数已经收齐，
    后面不会再有它的 ``tool_arguments_delta``。
    """

    delta: str = ""
    done: bool = False
    finish_reason: str | None = None
    # ---- 工具事件（与供应商无关）
    #
    # ``provider_call_id`` 只在该帧属于某一次具体调用时非空。
    # 只带 ``kind=tool_call`` 而没有 ID 的帧不是合法事件（解析器会跳过）。
    tool_call: ToolCall | None = None
    tool_arguments_delta: str | None = None
    provider_call_id: str | None = None
    tool_call_complete: bool = False
    kind: ModelChunkKind = ModelChunkKind.content
    # 路由在完整工具组装或可见正文到达前只接收进度信号，不携带推理原文或未完成的动作。
    progress: Literal["reasoning", "tool"] | None = None

    def is_tool_event(self) -> bool:
        """这一帧是不是工具事件（不是内容帧）。

        判据是"带了工具 payload"，不是"``kind`` 等于什么"：默认 ``kind``
        为 ``content`` 时也可能携带工具 payload（旧生产者不写 ``kind``）。
        """
        return (
            self.tool_call is not None
            or self.tool_arguments_delta is not None
            or self.tool_call_complete
        )



@dataclass
class ProbeResult:
    ok: bool
    detail: str
    latency_ms: int | None = None
    models: list[str] = field(default_factory=list)
    # Keep ok=False for clients expecting a bool; no visible output is not a rejection.
    inconclusive: bool = False


@dataclass
class Usage:
    prompt_tokens: int = 0
    completion_tokens: int = 0
    total_tokens: int = 0
    cost_estimate: float | None = None
    # None 表示供应商没有报告缓存读取量。显式的 0 才能计入命中率的分母。
    cached_tokens: int | None = None


class ModelUsageTracker:
    """Keep provider usage local to the task consuming the response stream."""

    def __init__(self) -> None:
        self._last_usage: ContextVar[Usage | None] = ContextVar("model_usage", default=None)

    @staticmethod
    def _cached_tokens(value: object) -> int | None:
        """兼容数字字符串，忽略无效的可选字段，避免影响正常回复。"""
        if type(value) is int and value >= 0:
            return value
        if isinstance(value, str) and value.isdecimal():
            return int(value)
        return None

    @property
    def last_usage(self) -> Usage | None:
        return self._last_usage.get()

    @last_usage.setter
    def last_usage(self, usage: Usage | None) -> None:
        self._last_usage.set(usage)


@runtime_checkable
class ModelProvider(Protocol):
    """所有 provider 适配器实现同一组方法。"""

    provider_id: str
    kind: ProviderKind

    def stream(self, request: ModelRequest) -> AsyncIterator[ModelChunk]:
        """逐段产出文本（异步生成器）。实现方必须在取消时抛 asyncio.CancelledError。"""
        ...

    async def probe(self) -> ProbeResult:
        """连接检查：不做真实生成，只验证鉴权与端点可达。"""
        ...


@dataclass(frozen=True)
class ModelTarget:
    """路由结果：一次轮次实际使用的 provider/model。"""

    provider_id: str
    model_id: str
    profile: str
    config_revision: int
    fallback_used: bool = False

    @property
    def label(self) -> str:
        return f"{self.provider_id}/{self.model_id}"


__all__ = [
    "DEFAULT_FIRST_RESPONSE_SECONDS",
    "DEFAULT_MODEL_TIMEOUT_SECONDS",
    "LEGACY_PROVIDER_KIND_ALIASES",
    "NATIVE_TOOLS_PROFILES",
    "PROFILE_CAPABILITIES",
    "TEXT_ROLE_SPECS",
    "TextRole",
    "PROVIDER_CAPABILITIES",
    "ChatMessageIn",
    "SystemLayout",
    "SystemSection",
    "ModelChunkKind",
    "ProviderToolReplay",
    "ToolCall",
    "ToolDefinition",
    "VideoPart",
    "has_videos",
    "ModelCapability",
    "ModelChunk",
    "ModelError",
    "ModelErrorKind",
    "ModelProvider",
    "ModelRequest",
    "ModelTarget",
    "ProbeResult",
    "ProviderKind",
    "Usage",
    "ADAPTER_NATIVE_TOOLS_KINDS",
    "kind_may_have_native_tools",
    "provider_native_tools_support",
    "kind_supports_profile",
    "normalize_provider_kind",
    "profile_supports_native_tools",
    "provider_capabilities",
    "required_capability",
]
