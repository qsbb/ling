"""Native choices for authoritatively scoped activity, desktop and live decision points.

These are proposals. Existing domain services recheck the real grant, claim execution and
record platform evidence. Chat text, model JSON and public stage speech do not authorize QQ.
"""

from __future__ import annotations

from collections.abc import Sequence
from typing import Any, TypedDict

from jsonschema import Draft202012Validator

from ling.kernel.behavior import parse_behavior_object
from ling.ports.model import ToolCall, ToolDefinition


def use_native(router, config, profile: str, *, external: bool = False) -> bool:
    """The adapter must be able to encode calls. A text-only adapter can still choose local actions."""
    if not config.dialogue.tools_enabled:
        return False
    probe = getattr(router, "native_tools_support", None)
    # A caller-supplied external tool still requires a native proposal, never model JSON.
    return bool(probe(config, profile)) if callable(probe) else external


def field(kind="string", **kwargs):
    return {"type": kind, **kwargs}


_ACTION_FIELDS = {
    "search": {"query": field(minLength=1, maxLength=200)},
    "public_search": {"source": field(minLength=1, maxLength=24), "topic": field("integer", minimum=0)},
    "public_open": {"result": field("integer", minimum=1)},
    "video_library": {"platform": field(enum=["bilibili", "douyin", "bilibili_popular"])},
    "write": {},
    "computer_use": {
        "scope_ref": field(minLength=1, maxLength=64),
        "goal": field(minLength=1, maxLength=1024),
        "check": field(enum=["explore", "review", "copy", "artifact"]),
    },
    "rest": {},
    "stop": {},
    "finish": {},
    "act": {"goal": field(minLength=1, maxLength=512)},
    "reach_out": {"goal": field(minLength=1, maxLength=512)},
    "edit_private": {},
    "open_work": {"file": field(minLength=1, maxLength=100)},
    "check_python": {"file": field(minLength=1, maxLength=100)},
    "save_work": {"text": field(minLength=1, maxLength=12000), "format": field(enum=["md", "py"])},
    "creative_draft": {
        "kind": field(enum=["creative_sketch", "photo_share"]),
        "caption": field(minLength=1, maxLength=1000),
        "image_prompt": field(minLength=1, maxLength=2000),
    },
    "share_link": {"knowledge_id": field(minLength=1, maxLength=128)},
    "start_live": {},
}
_LABELS = {
    "search": "检索获准的本地资料",
    "public_search": "从本次可用来源中选择一项，按公开兴趣编号检索。0 表示独立选题或沿用上次的公开词。",
    "public_open": "按已返回的结果编号打开或继续，读下一段正文或查看下一组视频采样帧。",
    "video_library": "选择已列出的片库来源或 bilibili_popular 公开热门。打开后再决定看什么。",
    "write": "提交当前已授权的桌面写作任务",
    "computer_use": "用已授权的电脑做这一步。scope_ref 从自用范围中选择，goal 写目的。explore 是探索，review 请本人验收，copy 仅核对副本出现，artifact 核对原件、导出并请本人验收",
    "rest": "维持原状",
    "stop": "停下当前活动或休息，不声明目标已完成",
    "finish": "已经从上一步的真实结果得到所需内容，结束这次活动",
    "act": "提出自己的新活动意向",
    "reach_out": "提交联系原受众的意向，不等于已发送",
    "edit_private": "在私稿中接着编辑刚读到的作品，下一步再决定如何写",
    "open_work": "读自己的作品",
    "check_python": "静态检查自己的作品，不执行",
    "save_work": "保存 Markdown 正文或 Python 源码。新版本自动命名并读回，连续原样保存不会新增版本。",
    "creative_draft": "保存一份画作或模拟拍照草稿。只记录配文和画面构思，不生图、不发送。",
    "share_link": "经既有投递层分享已核准的来源",
    "start_live": "在本次已授权的时段与舞台申请开播；平台回执另行验证",
}


def definitions(offered: Sequence[str], *, private_draft: bool = False) -> tuple[ToolDefinition, ...]:
    def fields(name: str) -> dict:
        if private_draft and name == "save_work":
            return {"text": _ACTION_FIELDS[name]["text"]}
        return _ACTION_FIELDS[name]

    return tuple(
        ToolDefinition(
            name="activity_" + name,
            description="将完整的 Markdown 正文保存为私人草稿。" if private_draft and name == "save_work" else _LABELS[name],
            parameters={
                "type": "object",
                "properties": fields(name),
                "required": list(fields(name)),
                "additionalProperties": False,
            },
        )
        for name in dict.fromkeys(offered)
        if name in _ACTION_FIELDS
    )


def arguments(call: ToolCall) -> dict[str, Any]:
    if not isinstance(call.arguments, str):
        raise ValueError("invalid action arguments")
    # 与 ToolCall 一样允许无参数操作省略空对象。
    return parse_behavior_object(call.arguments.strip() or "{}")


def resolve(call: ToolCall, offered: Sequence[ToolDefinition]) -> dict[str, Any] | None:
    spec = next((x for x in offered if x.name == call.name), None)
    if not spec or not call.provider_call_id.strip():
        return None
    try:
        args = arguments(call)
    except (ValueError, RecursionError):
        return None
    if not Draft202012Validator(spec.parameters).is_valid(args):
        return None
    return {"action": spec.name.removeprefix("activity_"), **args}

class RequestOptions(TypedDict, total=False):
    tools: Sequence[ToolDefinition]
    tool_choice: str


def options(view: Sequence[ToolDefinition]) -> RequestOptions:
    return {"tools":view,"tool_choice":"auto"} if view else {}
