"""Independent parser checks; caller's full material, not these aliases, owns provenance."""

import pytest

from ling.domains.understanding.solitude import gap_decision


@pytest.mark.parametrize(("answer", "expected"), [
    ({"decision": "pass", "basis": []}, ("pass", None)),
    ({"decision": "read", "ref": "r1", "basis": ["f1"]}, ("read", "r1")),
    ({"decision": "revise", "ref": "n1", "basis": ["f1", "n1"], "note": "再听听。"}, ("revise", "再听听。")),
    ({"decision": "shelve", "ref": "n1", "basis": []}, ("shelve", None)),
    ({"decision": "drop", "ref": "n1", "basis": []}, ("drop", None)),
    ({"decision": "choose", "ref": "o1", "basis": ["n1"]}, ("choose", "o1")),
    ({"decision": "keep", "basis": [], "note": "旧话还在。"}, None),
    ({"decision": "pass", "basis": [], "note": "不能额外写入。"}, None),
    ({"decision": "drop", "ref": "f1", "basis": []}, None),
    ({"decision": "read", "ref": "o1", "basis": []}, None),
    ({"decision": "choose", "ref": "o2", "basis": []}, None),
    ({"decision": "choose", "ref": "o1", "basis": [], "completed": True}, None),
    ({"decision": "pass", "basis": ["f1", "f1"]}, None),
    ({"decision": "pass", "basis": ["prior_round_f1"]}, None),
    ({"decision": "pass", "basis": [[]]}, None),
    ({"decision": [], "basis": []}, None),
])
def test_exact_gap_union(answer, expected):
    assert gap_decision(
        answer, allowed={"pass", "read", "revise", "shelve", "drop", "choose"},
        basis={"f1", "n1"}, previous="n1", readable={"r1"}, options={"o1"},
    ) == expected


def test_initial_keep_retains_only_nonempty_bounded_short_text():
    params = {"allowed": {"pass", "keep"}, "basis": {"f1"}, "previous": None,
              "readable": set(), "options": set()}
    assert gap_decision({"decision": "keep", "basis": [], "note": "  听雨。 "}, **params) == ("keep", "听雨。")
    for line in ("", "   ", "多" * 321, "多\n一句"):
        assert gap_decision({"decision": "keep", "basis": [], "note": line}, **params) is None


def test_derived_workshop_version_has_real_bytes_but_is_not_an_independent_original(tmp_path):
    from ling.domains.desktop import local_workshop

    actor = "test_role"
    desk = tmp_path / "actor-workspaces" / actor
    choice = {"action": "save_work", "format": "md", "text": "想留的一点雨声。"}
    assert not local_workshop.writable(tmp_path, actor)
    with pytest.raises(FileNotFoundError):
        local_workshop.perform(tmp_path, actor, "note1", 0, choice, derived=True)
    desk.mkdir(parents=True)
    receipt = local_workshop.perform(tmp_path, actor, "note1", 0, choice, derived=True)
    assert "text" not in receipt and "truncated" not in receipt
    assert (desk / receipt["file"]).read_text(encoding="utf-8") == choice["text"]
    assert local_workshop.derived_digest(tmp_path, actor, receipt["file"]) == receipt["sha256"]
    assert local_workshop.inventory(tmp_path, actor) == []
    with pytest.raises(ValueError):
        local_workshop.read_work(tmp_path, actor, receipt["file"])
    with pytest.raises(ValueError):
        local_workshop.perform(tmp_path, actor, "note1", 0, {**choice, "text": "不能覆盖"}, derived=True)
    with pytest.raises(ValueError):
        local_workshop.perform(tmp_path, actor, "note1", 0, {"action": "open_work", "file": receipt["file"]},
                               derived=True)
    ordinary = local_workshop.perform(tmp_path, actor, "note1", 0, choice)
    assert local_workshop.inventory(tmp_path, actor) == [ordinary["file"]]
    assert local_workshop.read_work(tmp_path, actor, ordinary["file"])["text"] == choice["text"]
