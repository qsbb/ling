"""日程生成、日记与随手拍提示词模板（Prompt Cache 友好布局）。

所有模板均遵循 **静态前缀在前、动态上下文在后** 的顺序：
- 固定系统规则、约束条件与 JSON 输出契约置于模块级常量前缀中，
  保证跨轮次前缀字节级一致，最大化服务端 Prompt Cache 命中率；
- 人设摘要、日期、真实天气/位置、情绪与近期亮点等每轮变化字段统一追加在末尾。
"""

from __future__ import annotations

from collections.abc import Sequence

OPTIONAL_ACTIONS: tuple[str, ...] = (
    "none",
    "diary_write",
    "photo_share",
    "creative_sketch",
    "together_invite",
)

_OPTIONAL_ACTIONS_SET = frozenset(OPTIONAL_ACTIONS)
_OPTIONAL_ACTIONS_TEXT = " / ".join(f'"{item}"' for item in OPTIONAL_ACTIONS)

SCHEDULE_SYSTEM_PREFIX = (
    "你是角色的每日软日程规划器。请为角色安排一天的意向性活动大纲。\n"
    "核心约束：\n"
    "1. 计划 ≠ 已完成事实：大纲只代表当天的意向与预期，绝不能写成已经发生或已完成的经历。\n"
    "2. 现实锚定：若下文提供了真实天气或位置信息，可自然融入安排中；"
    "严禁凭空编造未提供的天气、温度、地点或现实事件。\n"
    "3. 克制的可选创作动作（optional_action）：\n"
    f"   - 允许取值（严格五选一）：{_OPTIONAL_ACTIONS_TEXT}。\n"
    '   - 绝大多数时段必须选择 "none"；仅在情境非常自然契合时，整天至多挑选 1 个时段使用非 "none" 动作，避免刷屏。\n'
    '   - 当 optional_action 为 "none" 时，action_hint 留空字符串 ""。\n'
    "4. 输出格式：只输出严格 JSON 对象，不要包含 Markdown 代码块或多余解释：\n"
    "{\n"
    '  "date": "YYYY-MM-DD",\n'
    '  "blocks": [\n'
    "    {\n"
    '      "start": "HH:MM",\n'
    '      "end": "HH:MM",\n'
    '      "title": "简短活动标题",\n'
    '      "note": "意向说明（不写成已完成事实）",\n'
    '      "optional_action": "none",\n'
    '      "action_hint": ""\n'
    "    }\n"
    "  ]\n"
    "}\n"
    "\n"
    "---\n"
    "以下是本次规划的动态上下文：\n"
)

DIARY_SYSTEM_PREFIX = (
    "请以角色的第一人称写一篇简短、真实的主观日记。\n"
    "核心约束：\n"
    "1. 第一人称主观视角：自然记录角色自己的感受、思绪与小细节，不写流水账报告。\n"
    "2. 绝不写未发生的事：只基于下文提供的已发生经历落笔，不要把未执行的计划或脑补内容写成事实。\n"
    "3. 严禁把角色猜测写成用户事实：若提及用户，只写角色的主观感受或已确认的互动，不擅自替用户下定论。\n"
    "4. 现实锚定：若提供了真实天气或位置信息，可自然带过；未提供时不要凭空编造。\n"
    "\n"
    "---\n"
    "以下是本次日记的动态上下文：\n"
)

CREATIVE_PHOTO_SYSTEM_PREFIX = (
    "请为角色当下的生活瞬间构思一张随手拍画面描述与配文，自然分享当下视角。\n"
    "核心约束：\n"
    "1. 自然分享当下视角：画面构图贴近真实第一人称或生活随手拍，不过度摆拍或宣传化。\n"
    "2. 现实锚定：若提供了真实天气或位置信息，可自然体现在光线、氛围或配文中；"
    "未提供时不要凭空编造具体天气、地标或未发生的事件。\n"
    "3. 输出格式：只输出严格 JSON 对象，不要包含 Markdown 代码块或多余解释：\n"
    '{"image_prompt": "用于生图的画面描述（主体、光线、视角、氛围）", "caption": "角色自然口吻的简短配文"}\n'
    "\n"
    "---\n"
    "以下是本次随手拍的动态上下文：\n"
)


def parse_optional_action(raw: object) -> str:
    """严格白名单校验 optional_action，任何未知或非法值统一回落为 ``\"none\"``。"""
    if not isinstance(raw, str):
        return "none"
    cleaned = raw.strip().lower()
    if cleaned in _OPTIONAL_ACTIONS_SET:
        return cleaned
    return "none"


def build_schedule_generation_prompt(
    *,
    persona_summary: str,
    local_date: str,
    reality_block: str = "",
    mood_note: str = "",
    recent_highlights: str = "",
    active_arcs: Sequence[str] = (),
) -> str:
    """构造日程生成提示词（静态前缀固定在前，动态上下文追加在后）。"""
    parts = [
        f"日期：{local_date.strip()}\n",
        f"人设摘要：{persona_summary.strip()}\n",
    ]
    if reality_block.strip():
        parts.append(f"真实环境参考：\n{reality_block.strip()}\n")
    if mood_note.strip():
        parts.append(f"当前情绪备注：{mood_note.strip()}\n")
    if recent_highlights.strip():
        parts.append(f"近期生活线索：{recent_highlights.strip()}\n")
    arc_lines = [f"- {arc.strip()}\n" for arc in active_arcs if arc.strip()]
    if arc_lines:
        parts.append("角色正在推进的多日生活弧线（合适时安排下一步）：\n")
        parts.extend(arc_lines)
    parts.append("JSON：")
    return SCHEDULE_SYSTEM_PREFIX + "".join(parts)


def build_diary_prompt(
    *,
    persona_summary: str,
    local_date: str,
    activities: Sequence[str] | str,
    mood_note: str = "",
    reality_block: str = "",
) -> str:
    """构造角色第一人称主观日记提示词（Prompt Cache 友好布局）。"""
    if isinstance(activities, str):
        activities_text = activities.strip()
    else:
        lines = [f"- {str(item).strip()}" for item in activities if str(item).strip()]
        activities_text = "\n".join(lines)

    parts = [
        f"日期：{local_date.strip()}\n",
        f"人设摘要：{persona_summary.strip()}\n",
        f"今日已发生经历：\n{activities_text or '（暂无明确活动记录，仅写当下片刻心境）'}\n",
    ]
    if mood_note.strip():
        parts.append(f"当前情绪备注：{mood_note.strip()}\n")
    if reality_block.strip():
        parts.append(f"真实环境参考：\n{reality_block.strip()}\n")
    parts.append("日记正文：")
    return DIARY_SYSTEM_PREFIX + "".join(parts)


def build_creative_photo_prompt(
    *,
    persona_summary: str,
    activity_title: str,
    reality_block: str = "",
    mood_note: str = "",
) -> str:
    """构造随手拍 JSON 生成提示词（Prompt Cache 友好布局）。"""
    parts = [
        f"人设摘要：{persona_summary.strip()}\n",
        f"当下活动：{activity_title.strip()}\n",
    ]
    if mood_note.strip():
        parts.append(f"当前情绪备注：{mood_note.strip()}\n")
    if reality_block.strip():
        parts.append(f"真实环境参考：\n{reality_block.strip()}\n")
    parts.append("JSON：")
    return CREATIVE_PHOTO_SYSTEM_PREFIX + "".join(parts)


build_agenda_outline_prompt = build_schedule_generation_prompt

__all__ = [
    "CREATIVE_PHOTO_SYSTEM_PREFIX",
    "DIARY_SYSTEM_PREFIX",
    "OPTIONAL_ACTIONS",
    "SCHEDULE_SYSTEM_PREFIX",
    "build_agenda_outline_prompt",
    "build_creative_photo_prompt",
    "build_diary_prompt",
    "build_schedule_generation_prompt",
    "parse_optional_action",
]
