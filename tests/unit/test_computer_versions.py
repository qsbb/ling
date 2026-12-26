"""Exercise local version retention without a paired device or any user documents."""

import os
import sqlite3
import sys
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing

import pytest
from connectors.desktop.computer_files import Selection
from connectors.desktop.computer_versions import INDEX, Project


@pytest.fixture
def album(tmp_path):
    root = tmp_path.resolve()
    src = root / "初稿.txt"
    src.write_text("东岸 🚢", encoding="utf-8")
    folder = root / "地图档案"
    project = Project(folder, create=True)
    source = Selection(src)
    version = source.snapshot()
    assert project.start(source, version) == 1
    return project, source, version


def write(root, name, text):
    path = root / name
    path.write_text(text, encoding="utf-8")
    return Selection(path)


def test_reopen_restore_and_compare_never_overwrite_an_edit(album):
    project, source, initial = album
    folder = project.root.parent
    output = write(folder, "西岸.txt", "西岸🌙")
    version = output.snapshot()
    assert project.save(1, initial, output, version, "first") == (2, False)
    assert project.save(1, initial, output, version, "first") == (2, False)
    reopened = Project(project.root)
    assert reopened.id == project.id and reopened.start(output, version) == 2
    output.path.write_text("后来增加的渡船线", encoding="utf-8")
    assert reopened.compare(2, output) == "changed"
    with pytest.raises(ValueError):
        reopened.start(output, output.snapshot())
    with pytest.raises(FileExistsError):
        reopened.restore(2, output)
    assert output.path.read_text(encoding="utf-8") == "后来增加的渡船线"
    assert reopened.record_change(2, output) == (3, False)
    copy = Selection(folder / "找回的副本.txt")
    reopened.restore(2, copy)
    assert reopened.compare(2, copy) == "same_content"
    assert copy.path.read_text(encoding="utf-8") == "西岸🌙"
    assert reopened.start(copy, copy.snapshot(), base=2) == 2
    assert reopened.compare(1, source) == "same"
    head, history = reopened.list_versions()
    assert head == 3
    assert [(v.number, v.kind, v.base) for v in history] == [
        (1, "source", None),
        (2, "export", 1),
        (3, "change", 2),
    ]
    assert source.snapshot() == initial


def test_parallel_outputs_both_survive_and_only_one_advances_the_head(album):
    project, source, initial = album
    folder = project.root.parent

    def save(i):
        output = write(folder, f"变体{i}.txt", str(i))
        p = Project(project.root)
        return p.save(1, initial, output, output.snapshot(), str(i))

    with ThreadPoolExecutor(max_workers=2) as executor:
        results = list(executor.map(save, [1, 2]))
    assert sorted(results) == [(2, False), (3, True)]
    head, history = project.list_versions()
    assert head == 2 and len(history) == 3
    assert history[2].base == 1 and history[2].separate
    for i, (number, _) in enumerate(results, 1):
        target = Selection(folder / f"找回{i}.txt")
        project.restore(number, target)
        assert target.path.read_text() == str(i)
    assert source.snapshot() == initial


def test_same_content_replacement_requires_an_explicit_version(album):
    project, source, version = album
    data = source.path.read_bytes()
    replacement = source.path.with_name("replacement")
    replacement.write_bytes(data)
    os.replace(replacement, source.path)
    assert project.compare(1, source) == "same_content"
    with pytest.raises(ValueError):
        project.start(source, source.snapshot())
    assert project.start(source, source.snapshot(), base=1) == 1
    with pytest.raises(ValueError):
        project.start(source, version, base=1)


def test_failed_or_tampered_version_never_writes_a_restoration(album):
    project, _, _ = album
    folder = project.root.parent
    target = Selection(folder / "只找回完整版本.txt")
    with closing(sqlite3.connect(project.db.path)) as db, db:
        db.execute("UPDATE versions SET data=? WHERE number=1", (b"changed",))
    with pytest.raises(ValueError):
        project.restore(1, target)
    assert not target.path.exists()
    with pytest.raises(ValueError):
        project.restore(1, Selection(project.root / "misplaced"))
    with pytest.raises(ValueError):
        project.restore(2**68, target)


def test_unrecognized_directory_and_replaced_index_are_not_writable(album):
    project, source, initial = album
    folder = project.root.parent
    with pytest.raises(ValueError):
        Project(folder, create=True)
    with pytest.raises(FileNotFoundError):
        Project(folder / "missing")
    old = project.db.path.with_name("old.db")
    project.db.path.rename(old)
    replacement = project.db.path
    replacement.write_bytes(b"cannot write here")
    with pytest.raises(ValueError):
        project.record_change(1, source)
    with pytest.raises(ValueError):
        Project(project.root, create=True)
    assert source.snapshot() == initial and replacement.read_bytes() == b"cannot write here"
    assert not (folder / INDEX).exists()


def test_archive_validates_the_actual_selected_output_and_token(album):
    project, source, initial = album
    target = write(project.root.parent, "新建.txt", "1")
    chosen = target.snapshot()
    target.path.write_bytes(b"2")
    with pytest.raises(ValueError):
        project.save(1, initial, target, chosen, "out")
    other = target.snapshot()
    assert project.save(1, initial, target, other, "out") == (2, False)
    with pytest.raises(ValueError):
        project.save(1, initial, source, initial, "out")
    with pytest.raises(ValueError):
        project.save(1, other, target, other, "new")
    assert project.list_versions()[0] == 2


@pytest.mark.skipif(sys.platform == "win32", reason="Windows links need additional privileges")
def test_cannot_follow_an_index_or_journal_link(album):
    project, source, _ = album
    journal = project.db.path.with_name(INDEX + "-journal")
    journal.symlink_to(source.path)
    with pytest.raises(ValueError):
        project.record_change(1, source)
    assert source.path.read_text(encoding="utf-8") == "东岸 🚢"


def test_cli_reopen_and_restore_are_offline(tmp_path, monkeypatch, capsys):
    from connectors.desktop.__main__ import main

    root = tmp_path.resolve()
    original = root / "原件.txt"
    original.write_text("渡船", encoding="utf-8")
    project = root / "project"
    work = root / "工作副本.txt"
    recovered = root / "恢复.txt"

    def run(*args):
        monkeypatch.setattr(sys, "argv", ["desktop", "--project", str(project), *map(str, args)])
        monkeypatch.delenv("LING_DESKTOP_TOKEN", raising=False)
        assert main() == 0
        return capsys.readouterr().out

    assert "v1" in run("--original", original, "--prepare-copy", work)
    assert work.read_bytes() == original.read_bytes()
    assert "起始原件" in run("--list-versions")
    assert "内容相同" in run("--compare-version", 1, "--original", work)
    work.write_text("渡船停航", encoding="utf-8")
    assert "无法判定修改者" in run("--compare-version", 1, "--original", work)
    assert "v2" in run("--record-change", "--base-version", 1, "--original", work)
    assert "v2" in run("--restore-version", 2, "--prepare-copy", recovered)
    assert recovered.read_bytes() == work.read_bytes()
    with pytest.raises(SystemExit) as error:
        run("--restore-version", 1, "--prepare-copy", recovered)
    assert error.value.code and recovered.read_bytes() == work.read_bytes()
    for extra in (
        ("--list-versions", "--computer", "window"),
        ("--compare-version", 1, "--original", work, "--url", "http://example.test"),
        ("--restore-version", 2, "--original", work),
        ("--record-change", "--original", work),
        ("--base-version", 100, "--original", work, "--prepare-copy", root / "not-created"),
    ):
        with pytest.raises(SystemExit) as error:
            run(*extra)
        assert error.value.code
    assert not (root / "not-created").exists()


def test_reject_unrelated_database_and_never_downgrade_a_newer_one(tmp_path):
    folder = tmp_path.resolve()
    path = folder / INDEX
    with closing(sqlite3.connect(path)) as db, db:
        db.execute("CREATE TABLE project(id TEXT PRIMARY KEY, head INTEGER)")
        db.execute("INSERT INTO project VALUES (?, NULL)", ("e" * 32,))
    prior = path.read_bytes()
    with pytest.raises(ValueError):
        Project(folder, create=True)
    assert prior == path.read_bytes()
    project = Project(folder / "地图", create=True)
    with closing(sqlite3.connect(project.db.path)) as db, db:
        db.execute("PRAGMA user_version = 2")
    with pytest.raises(ValueError):
        project.list_versions()
    with pytest.raises(ValueError):
        Project(project.root, create=True)
