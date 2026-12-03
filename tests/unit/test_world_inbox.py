"""Synthetic sources only. No credentials, QQ/NAS connections, or live model."""
import json

import pytest

from ling.domains.role_inheritance.extraction import MAX_PARTS, InheritanceError, extract
from ling.domains.role_inheritance.service import (
    ClaimEdit,
    apply_review,
    approved,
    chat_material,
    lookup_shelf,
    remove_shelf,
)


async def test_mixed_part_budget_atomicity_and_stable_locations():
    calls = []

    async def model(system, raw):
        data = json.loads(raw)
        span = data["spans"][0]
        calls.append(data["part"])
        assert "LOCAL_MARK" not in system
        proof = [{"span_id": span["span_id"], "quote": span["text"][:3]}]
        if data["part"] == 2:
            # A valid first person followed by invalid evidence cannot survive the part.
            return json.dumps({"people": [
                dict(id="a", label="half_draft", role="uncertain", evidence=proof),
                dict(id="b", label="invalid", role="focus",
                     evidence=[{"span_id": "foreign", "quote": "not here"}]),
            ], "claims": []})
        return json.dumps({"people": [], "claims": [{
            "kind": "world", "text": "虚构地区", "people": [], "awareness": "unknown",
            "strength": "inferred", "evidence": proof,
        }]})

    source = ("LOCAL_MARK" + "山" * 388 + "\n") * 219
    draft = await extract("mixed", source, focus="自动", jsonl=False, model=model)
    assert calls == list(range(1, MAX_PARTS + 1))
    assert draft.parts[1].status == "invalid" and draft.parts[-1].status == "budget"
    assert draft.parts[-1].last == "s219_0"
    assert (draft.parts[-1].end_line, draft.parts[-1].end_column) == (219, 398)
    assert draft.parts[MAX_PARTS].start_line == draft.parts[MAX_PARTS-1].end_line + 1
    assert len(draft.people) == 0 and all(not c.accepted for c in draft.claims)
    assert len(draft.claims) == 1  # repeated same fact, no person binding
    with pytest.raises(InheritanceError, match="no_approved_candidates"):
        approved(draft)
    selection = approved(apply_review(draft, people_edits=[], additions=[], claim_edits=[
        ClaimEdit(draft.claims[0].id, "私人世界设定", True),
    ]))
    assert selection.parts == draft.parts and chat_material(selection) == []
    assert lookup_shelf(selection, "world", "世界设定")[0]["sources"] == ["s1_0"]


async def test_same_label_no_bind_or_reveal_private_narration():
    async def model(_, raw):
        span = json.loads(raw)["spans"][0]
        evidence = [{"span_id": span["span_id"], "quote": "甲"}]
        people = [dict(id=i, label="甲", role=r, evidence=evidence) for i, r in [
            ("a", "focus"), ("b", "counterpart")]]
        base = dict(awareness="witnessed", strength="explicit", evidence=evidence)
        claims = [
            dict(**base, kind="style", text="甲一说话干脆", people=["a"], known_by=["a"]),
            dict(**base, kind="contact", text="甲二习惯用化名", people=["b"], known_by=["b"]),
            dict(**base, kind="worldbook", text="甲一知道备用门位置", people=[],
                 known_by=["a"], keys=["备用门"]),
            dict(**base, kind="plot", text="周末也许相见", people=["a", "b"], known_by=["a"]),
            dict(**base, kind="world", text="提到甲一但只有甲二知道", people=["a"], known_by=["b"]),
        ]
        return json.dumps(dict(people=people, claims=claims))

    draft = await extract("mixed", "甲是两个不同的人", focus="甲一", jsonl=False, model=model)
    selected = approved(apply_review(draft, people_edits=[], additions=[], claim_edits=[
        ClaimEdit(c.id, c.text, True) for c in draft.claims
    ]))
    assert [m["kind"] for m in chat_material(selected)] == ["style"]
    assert [m["kind"] for m in chat_material(selected, message="备用门呢？")] == ["style", "worldbook"]
    assert [m["kind"] for m in chat_material(selected, perspective="p1_b")] == ["contact", "world"]
    with pytest.raises(InheritanceError):
        chat_material(selected, perspective="some_real_qq_account")
    assert lookup_shelf(selected, "plot", "")[0]["hypothetical"] is True
    withdrawn = remove_shelf(selected, "worldbook")
    assert [m["kind"] for m in chat_material(withdrawn, message="备用门呢？")] == ["style"]
    assert not lookup_shelf(withdrawn, "worldbook", "备用门")
    # Owner can restrict a potentially misclassified memory, never promote a plot to memory.
    restricted = apply_review(draft, people_edits=[], additions=[], claim_edits=[
        ClaimEdit(draft.claims[0].id, "仅作剧情构想", True, as_plot=True),
        ClaimEdit(draft.claims[4].id, draft.claims[4].text, True, private_to_author=True),
    ])
    assert chat_material(approved(restricted)) == []
    with pytest.raises(InheritanceError, match="invalid_review"):
        chat_material(approved(restricted), perspective="p1_b")  # unused identity removed


async def test_all_invalid_no_silent_empty_result():
    async def model(_, __):
        return "not JSON"
    with pytest.raises(InheritanceError, match="invalid_model_response"):
        await extract("mixed", "模拟剧情", focus="自动", jsonl=False, model=model)


async def test_alias_join_only_by_explicit_review_and_no_collapsing_relation():
    from ling.domains.role_inheritance.service import PersonEdit

    async def model(_, raw):
        req = json.loads(raw)
        idx = req["part"]
        proof = [{"span_id": req["spans"][0]["span_id"], "quote": "甲"}]
        return json.dumps({
            "people": [{"id": "p", "label": "甲" if idx == 1 else "阿甲", "role": "focus",
                        "evidence": proof}],
            "claims": [dict(kind="style", text=f"片段{idx}的表达习惯", people=["p"], known_by=["p"],
                            awareness="witnessed", strength="inferred", evidence=proof)],
        })
    source = "甲" * 7_000
    draft = await extract("mixed", source, focus="甲", jsonl=False, model=model)
    selected = [ClaimEdit(c.id, c.text, True) for c in draft.claims]
    unmerged = approved(apply_review(draft, people_edits=[], claim_edits=selected, additions=[]))
    assert len(unmerged.people) == 2 and chat_material(unmerged) == []
    merged = approved(apply_review(draft, people_edits=[
        PersonEdit("p2_p", "阿甲", "focus", merge_into="p1_p"),
    ], claim_edits=selected, additions=[]))
    assert [p.aliases for p in merged.people] == [["阿甲"]]
    assert len(merged.people[0].evidence) == 2 and len(chat_material(merged)) == 2
    for target in ["p2_p", "other:person_id"]:
        with pytest.raises(InheritanceError, match="invalid_review"):
            apply_review(draft, people_edits=[PersonEdit("p2_p", "阿甲", "focus", merge_into=target)],
                         claim_edits=[], additions=[])


async def test_file_boundaries_and_private_local_source_labels():
    from ling.domains.role_inheritance.extraction import Document, parse_source
    docs = [Document(first_line=1, label="作者草案.txt"), Document(first_line=3, label="书中正文.md")]
    seen = []
    async def model(system, raw):
        assert "草案.txt" not in system + raw and "正文.md" not in system + raw
        req = json.loads(raw)
        span = req["spans"][0]
        seen.append(span["span_id"])
        return json.dumps(dict(people=[], claims=[dict(
            kind="world", text=f"设定{req['part']}", people=[], awareness="unknown", strength="inferred",
            evidence=[dict(span_id=span["span_id"], quote=span["text"][:3])],
        )]))
    raw = "作者笔记：甲\n\n小说小节：乙"
    draft = await extract("mixed", raw, documents=docs, focus="自动", jsonl=False, model=model)
    assert seen == ["s1_0", "s3_0"]
    assert [(p.document, p.start_line, p.start_column, p.end_line, p.end_column) for p in draft.parts] == [
        ("作者草案.txt", 1, 1, 1, 6), ("书中正文.md", 1, 1, 1, 6),
    ]
    assert [(e.document, e.document_line) for c in draft.claims for e in c.evidence] == [
        ("作者草案.txt", 1), ("书中正文.md", 1),
    ]
    with pytest.raises(InheritanceError):
        parse_source("mixed", raw, jsonl=False, documents=list(reversed(docs)))
