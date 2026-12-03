"""Synthetic long materials exercise boundaries, not model quality."""
from __future__ import annotations

import json

import pytest

from ling.domains.role_inheritance.extraction import (
    MAX_MIXED_SOURCE,
    MAX_PARTS,
    Document,
    InheritanceError,
    extract,
    parse_source,
)


async def test_long_mixed_source_preserves_precise_remainder_across_original_documents() -> None:
    novel = [
        f"第{i+1}段，白栈道的巡查笔记。"
        + "梅昼关上窗，听见雨落到栏杆。远方的纸灯还亮着，她把潮湿的外套放回玄关。" * 5
        for i in range(100)
    ]
    worldbook = json.dumps({"entries": [
        {"keys": [f"白栈道灾报{i+1}"], "text": "这是虚构世界设定。白栈道各站的钟晚五分钟，巡夜人会查看应急纸册。"}
        for i in range(125)
    ]}, ensure_ascii=False, indent=2).splitlines()
    chat = [json.dumps({
        "speaker": "梅昼" if i % 2 == 0 else "石函",
        "time": f"2026-12-01 {9 + i // 60 % 12:02d}:{i % 60:02d}:00",
        "text": "我先去白栈道送雨伞，等回廊稍微安静以后再把书的第三章发给你。" * 2,
    }, ensure_ascii=False) for i in range(1_000)]
    names = ("虚构小说.md", "虚构世界书.json", "合成聊天.jsonl")
    documents = [
        Document(first_line=1, label=names[0]),
        Document(first_line=len(novel) + 1, label=names[1]),
        Document(first_line=len(novel) + len(worldbook) + 1, label=names[2]),
    ]
    lines = [*novel, *worldbook]
    used = sum(len(line) + 1 for line in lines)
    for message in chat:
        if used + len(message) + 1 > MAX_MIXED_SOURCE:
            break
        used += len(message) + 1
        lines.append(message)
    source = "\n".join(lines)
    assert len(source) > 95_800
    seen: dict[str, str] = {}

    async def model(system: str, user: str) -> str:
        assert not any(n in system + user for n in names)
        request = json.loads(user)
        assert not seen or request["part"] <= MAX_PARTS
        for span in request['spans']:
            assert span["span_id"] not in seen
            seen[span["span_id"]] = span["text"]
        if request["part"] == 3:
            raise InheritanceError("model_unavailable")
        return '{"people":[],"claims":[]}'

    draft = await extract("mixed", source, focus="梅昼", jsonl=False, model=model, documents=documents)
    assert len(draft.parts) > MAX_PARTS
    assert sum(part.status == "ok" for part in draft.parts) == MAX_PARTS - 1
    assert draft.parts[2].status == "unavailable"
    assert all(part.status == "budget" for part in draft.parts[MAX_PARTS:])
    spans = parse_source("mixed", source, jsonl=False, documents=documents)
    expected = {span.id: span.text for span in spans}
    assert all(expected[key] == value for key, value in seen.items())
    for part in draft.parts:
        origin = next(d.first_line - 1 for d in documents if d.label == part.document)
        first_id = f"s{origin + part.start_line}_{part.start_column - 1}"
        first, last = expected[first_id], expected[part.last]
        line, offset = map(int, part.last[1:].split("_"))
        assert part.first == first_id and part.end_line == line - origin
        assert part.end_column == offset + len(last)
        assert lines[origin + part.start_line - 1][part.start_column - 1:].startswith(first)
        assert lines[line - 1][:part.end_column].endswith(last)
        assert (part.first in seen) == (part.status != "budget")
    # In mixed mode JSONL remains source text rather than granting an identity.
    assert any('{"speaker": "石函"' in span.text for span in spans if span.document == documents[2])
    assert draft.people == [] and draft.claims == []


@pytest.mark.parametrize("kind", ["qq", "wechat"])
def test_chat_jsonl_requires_normalized_speaker_text_schema_not_an_account_backup(kind) -> None:
    accepted = '{"speaker":"梅昼","text":"雨伞留在门厅","time":"09:12"}'
    assert parse_source(kind, accepted, jsonl=True)[0].text == "09:12 梅昼：雨伞留在门厅"
    # Typical account/export shapes are not treated as normalized chat messages.
    for raw in ('{"sender_id":"20001","message":"雨伞留在门厅"}', '[{"sender":"A","message":"hi"}]'):
        with pytest.raises(InheritanceError, match="invalid_chat_jsonl"):
            parse_source(kind, raw, jsonl=True)
