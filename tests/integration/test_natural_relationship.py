"""Subjective descriptions survive the exchange, revision and next choice paths."""

import json

import pytest
from sqlalchemy import select

from ling import worker
from ling.domains.relationship.concepts import display_nodes, parse_reflection
from ling.infra.db import session_scope
from ling.infra.models import PromptSnapshot, RelationshipEvent, RelationshipState, Subject
from tests.integration.test_independent_onebot import _prompt_lines
from tests.integration.test_relationship_reflection import _packet
from tests.integration.test_relationship_reflection import extractor as extractor

pytestmark = pytest.mark.w0_web


def edit(value, group=False):
    key = "group_relationship" if group else "relationship"
    return parse_reflection(json.dumps([{key: value}], ensure_ascii=False), group=group)


def test_revisable_description_needs_no_taxonomy_and_cannot_choose_identity():
    for group in (True, False):
        result = edit("我愿意跟她说话，还不想托她保管草稿。", group)
        assert result and result.group is group
        assert json.loads(result.note) == {"view": "我愿意跟她说话，还不想托她保管草稿。"}
        assert edit({"view": "我还说不上来。", "aspects": []}, group)
        assert not edit(" ", group)
        assert not edit({"view": "喜欢", "target": "P2"}, group)
        assert not edit({"view": "熟人", "trust_level": "owner"}, group)
        assert not edit({"view": "朋友", "aspects": [{"name": "我怎么分", "meaning": 90}]}, group)
        assert not edit({"view": "愿意", "aspects": [{"name": "她", "subject_id": "P2"}]}, group)
        assert not edit({"change": "只有理由"}, group)
        assert not edit({"view": "愿意", "aspects": [{"name": "她", "view": "不了", "children": [], "aspects": []}]}, group)
    assert not display_nodes('{"actor_id":"other"}')
    assert display_nodes('{"change":"曾用的概念名"}')[0]["text"] == "曾用的概念名"
    assert display_nodes('{"相处":"慢慢来"}') == [{"name": "相处", "text": "慢慢来", "children": []}]


async def test_role_defines_reclassifies_and_explains_without_authority(logged_in, extractor):
    client = logged_in.client
    sid = logged_in.subject_id
    wid = (await client.post("/v1/sessions", json={"title": "校稿"})).json()["session_id"]
    start = "我想和她一起读书，但有些话想晚点再说。"
    revision = {
        "view": "有趣的图会想先给她看。",
        "aspects": [
            {"name": "一起试错", "meaning": "我愿意先把什么交给她", "aspects": [
                {"name": "交给她看", "view": "校对放心，结局我自己决定", "uncertainty": "还没一起赶过截稿日"},
            ]},
            {"name": "共读", "view": "熟悉她的读法，可现在想聊画画"},
        ],
        "change": "这次她指出了引文的出处，我才把校对和分享分开想。",
    }
    async with session_scope() as db:
        before = (await db.get_one(Subject, sid)).trust_level
    first = await _packet(logged_in, wid, "我想听听你读书时喜欢哪些地方。")
    extractor.answer = json.dumps([{"relationship": start}], ensure_ascii=False)
    await worker.handle_memory_extract(first)
    assert len(extractor.seen) == 1 and "不用打分" in extractor.instructions[0]
    assert "不用打分" not in extractor.seen[0]
    second = await _packet(logged_in, wid, "第三段引用出自我正在看的书，我只核对了引文。")
    extractor.answer = json.dumps([{"relationship": revision}], ensure_ascii=False)
    await worker.handle_memory_extract(second)
    assert len(extractor.seen) == 2 and start in extractor.seen[1]
    endpoint = f"/v1/relationship/reflections/{wid}"
    detail = (await client.get(endpoint)).json()
    assert detail["current"]["change"] == revision["change"]
    branch = detail["current"]["nodes"][1]
    assert branch["meaning"] == "我愿意先把什么交给她"
    assert branch["children"][0]["view"] == "校对放心，结局我自己决定"
    assert branch["children"][0]["uncertainty"] == "还没一起赶过截稿日"
    assert detail["history"][0]["nodes"][0]["text"] == start
    third = await _packet(logged_in, wid, "你现在想起我时，会先想到什么？")
    async with session_scope() as db:
        compiled = await db.scalar(select(PromptSnapshot).where(PromptSnapshot.turn_id == third["turn_id"]))
        lane = _prompt_lines(compiled.payload, lanes={"relationship"})
        for phrase in ("有趣的图", "校对放心", "还没一起赶过截稿日", "熟悉她的读法"):
            assert phrase in lane
        assert start not in lane
    extractor.answer = '[{"relationship":{"view":"我更想一起画画。","change":"合在一起看就够了。"}}]'
    await worker.handle_memory_extract(third)
    detail = (await client.get(endpoint)).json()
    assert len(detail["current"]["nodes"]) == 1
    assert detail["history"][0]["nodes"][1]["name"] == "一起试错"
    assert len(extractor.seen) == 3
    async with session_scope() as db:
        assert (await db.get_one(Subject, sid)).trust_level == before
        state = await db.scalar(select(RelationshipState).where(RelationshipState.subject_id == sid))
        assert state is None or (state.trust, state.familiarity) == (0.0, 0.0)
        notes = list(await db.scalars(select(RelationshipEvent).where(RelationshipEvent.kind == "subjective_view")))
        assert len(notes) == 3 and all(row.weight == 0 for row in notes)
