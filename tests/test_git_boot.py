from __future__ import annotations

import json
import sys
from types import SimpleNamespace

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


@pytest.mark.parametrize("role", ["api", "worker"])
@pytest.mark.parametrize("change", ["open", "different_task", "closed", "schema_drift"])
def test_no_business_entrypoint_before_release_and_second_check(
    role, change, tmp_path, monkeypatch, capsys
):
    commit = "c" * 40
    (tmp_path / ".revision").write_text(commit)
    root = tmp_path / "src/ling"
    (root / "kernel").mkdir(parents=True)
    for name in ("__init__", "app", "worker", "kernel/turn"):
        (root / (name + ".py")).write_text("pass")
    permit = tmp_path / "permit.json"
    data = dict(commit=commit, mode="check", task="first")
    permit.write_text(json.dumps(data))
    events = []

    async def check(grant):
        events.append(grant["mode"])
        if grant["mode"] == "open" and change == "schema_drift":
            raise RuntimeError("Incompatible database")

    def release(_delay):
        assert events == ["check"]
        assert capsys.readouterr().out.strip() == f"LING_SOURCE_CHECKED {role} {commit} first"
        grant = {**data, "mode": "closed" if change == "closed" else "open"}
        if change == "different_task":
            grant["task"] = "second"
        permit.write_text(json.dumps(grant))

    def resolve(module):
        file = "__init__" if module == "ling" else module[5:].replace(".", "/")
        return SimpleNamespace(origin=str(root / (file + ".py")))

    monkeypatch.setattr(git_boot, "APP", tmp_path)
    monkeypatch.setattr(git_boot, "HERE", tmp_path)
    monkeypatch.setattr(git_boot, "sys", SimpleNamespace(path=[]))
    monkeypatch.setattr(git_boot, "time", SimpleNamespace(sleep=release))
    monkeypatch.setattr(git_boot, "check_database", check)
    monkeypatch.setattr(
        git_boot, "importlib", SimpleNamespace(util=SimpleNamespace(find_spec=resolve))
    )
    monkeypatch.setattr(
        git_boot, "runpy", SimpleNamespace(run_module=lambda name, **kw: events.append(name))
    )
    monkeypatch.setitem(
        sys.modules, "uvicorn", SimpleNamespace(run=lambda name, **kw: events.append(name))
    )
    monkeypatch.setenv("LING_COMMIT", commit)
    monkeypatch.delenv("LING_APP_IMAGE", raising=False)
    monkeypatch.delenv("LING_RUN_MIGRATIONS", raising=False)
    if change == "open":
        git_boot.main(role)
        assert events == ["check", "open", "ling.worker" if role == "worker" else "ling.app:app"]
    else:
        with pytest.raises(RuntimeError):
            git_boot.main(role)
        assert events == (["check", "open"] if change == "schema_drift" else ["check"])
