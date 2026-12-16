"""Respond to the actual per-request menu, never generate a server-side nickname in tests."""

import re
from typing import Any


def with_action_code(deltas: dict | list[dict], request: dict[str, Any]) -> dict | list[dict]:
    def resolve(item: dict) -> dict:
        text = item.get("content")
        if not isinstance(text, str) or "{code}" not in text:
            return item
        content = [m.get("content") for m in request["messages"] if m["role"] == "system"]
        if text.startswith("<<<"):
            menu = next(part for part in content if isinstance(part, str) and "群聊输出。" in part)
            match = re.search(r" ([A-HJ-NP-Z2-9]{4})/>>>", menu)
            assert match
            return {**item, "content": text.replace("{code}", match[1])}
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
