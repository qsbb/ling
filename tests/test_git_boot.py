from __future__ import annotations

import json

import pytest
from deploy.update import git_boot, git_schema


@pytest.mark.parametrize("mode", ["closed", "check", "open", "other"])
def test_startup_needs_explicit_permission(tmp_path, mode):
    commit = "a" * 40
    path = tmp_path / "permit.json"
    with pytest.raises(FileNotFoundError):
        git_boot.permission(path, commit)
    data = {"commit": commit, "mode": mode}
    path.write_text(json.dumps(data))
    with pytest.raises(RuntimeError):
        git_boot.permission(path, "b" * 40)
    if mode in ("open", "check"):
        assert git_boot.permission(path, commit) == data
    else:
        with pytest.raises(RuntimeError):
            git_boot.permission(path, commit)


def test_inconsistent_database_facts_are_never_a_completed_transition():
    base = dict(
        tables=True, cluster="test", database="ling", heads=[git_schema.BEFORE], columns=None
    )
    assert git_schema.revision(base) == git_schema.BEFORE
    for change in [
        {"tables": False},
        {"heads": []},
        {"heads": [git_schema.AFTER]},
        {"heads": [git_schema.BEFORE, git_schema.AFTER]},
        {"columns": {"night": []}},
    ]:
        with pytest.raises(ValueError):
            git_schema.revision({**base, **change})
