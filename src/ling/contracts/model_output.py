"""Decode model results without silently resolving contradictory fields."""

import json
from typing import Never


def _unique_fields(pairs: list[tuple[str, object]]) -> dict:
    result: dict[str, object] = {}
    for key, value in pairs:
        if key in result:
            raise ValueError("duplicate field")
        result[key] = value
    return result


def _reject_constant(value: str) -> Never:
    raise ValueError("invalid JSON number")


def parse_model_json(text: str) -> object:
    return json.loads(text, object_pairs_hook=_unique_fields, parse_constant=_reject_constant)


def unwrap_json_fence(raw: str) -> str:
    """Allow a fence around the entire response only. Never salvage an object from a fragment."""
    text = raw.strip()
    start, _, rest = text.partition("\n")
    body, sep, end = rest.rpartition("\n")
    if start.strip().lower() in {"```", "```json"} and sep and end.strip() == "```":
        return body.strip()
    return text
