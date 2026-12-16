"""Respond to the actual per-request menu, never generate a server-side nickname in tests."""

import re
from typing import Any


def reply_for_menu(text: str, messages: list[dict[str, Any]]) -> str:
    """Use the group reply format only when the current system menu offers it."""
    if any(
        m.get("role") == "system" and isinstance(m.get("content"), str)
        and re.search(r"(?m)^群聊输出。[^\n]*\n普通发言 +<<<REPLY>>>正文<<<REPLY/>>>$", m["content"])
        for m in messages
    ):
        return f"<<<REPLY>>>{text}<<<REPLY/>>>"
    return text


def with_action_code(deltas: dict | list[dict], request: dict[str, Any]) -> dict | list[dict]:
    def resolve(item: dict) -> dict:
        text = item.get("content")
        if not isinstance(text, str) or "{code}" not in text:
            return item
        content = [m.get("content") for m in request["messages"] if m["role"] == "system"]
        if not text.startswith("<<动作 {code} "):
            return item
        menu = next(
            part for part in content if isinstance(part, str) and "附加动作只在第一行写" in part
        )
        match = re.search("<<动作 ([A-HJ-NP-Z2-9]{4}) ", menu)
        assert match
        for action in text.split(" ", 2)[2].split(">>", 1)[0].split(" | "):
            assert action.split(" ", 1)[0] in menu
        return {**item, "content": text.replace("{code}", match[1], 1)}

    return [resolve(item) for item in deltas] if isinstance(deltas, list) else resolve(deltas)
