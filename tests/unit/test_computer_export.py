"""Only files created by this test are used, including on a noninteractive Windows host."""

import os
import sys
from dataclasses import replace
from types import SimpleNamespace

import pytest
from connectors.desktop import __main__ as cli
from connectors.desktop import windows
from connectors.desktop.__main__ import main
from connectors.desktop.computer_export import Export

from ling.contracts import computer_use as c


@pytest.fixture
def plan(tmp_path):
    root = tmp_path.resolve()
    source = root / "渡口 图稿.txt"
    source.write_bytes("原图 🌙".encode())
    return Export(source, root / "工作中.txt", root / "作品.json", "json")


def test_local_dialog_selects_new_paths_and_does_not_write_until_confirmed(plan, monkeypatch):
    def answer(choice, folder=""):
        values = iter([f'"{plan.original}"', str(plan.draft), str(plan.output), folder, choice])
        monkeypatch.setattr("builtins.input", lambda _: next(values))

    answer("NO")
    with pytest.raises(ValueError, match="取消"):
        Export.ask("json")
    answer("YES")
    assert Export.ask("json") == plan
    answer("YES", str(plan.output.parent / "历史"))
    assert Export.ask("json").project == plan.output.parent / "历史"
    witness, work = plan.selections()
    assert witness.source.path == plan.original and work.path == plan.draft
    assert list(plan.original.parent.iterdir()) == [plan.original]


@pytest.mark.parametrize("invalid", ["original", "draft", "collision", "project", "occupied"])
def test_local_dialog_never_overwrites_or_nests_in_the_archive(plan, invalid):
    if invalid == "original":
        plan = replace(plan, output=plan.original)
    if invalid == "draft":
        plan = replace(plan, draft=plan.original)
    if invalid == "collision":
        plan = replace(plan, draft=plan.output)
    if invalid == "project":
        plan = replace(plan, project=plan.original.parent)
    if invalid == "occupied":
        plan.draft.write_bytes(b"keep")
    before = {p.name: p.read_bytes() for p in plan.original.parent.iterdir()}
    with pytest.raises((OSError, ValueError)):
        plan.selections()
    assert before == {p.name: p.read_bytes() for p in plan.original.parent.iterdir()}


@pytest.mark.parametrize(
    "options",
    [
        ["--computer", "field"],
        ["--computer", "window", "--prepare-copy", "unused"],
        ["--computer", "desktop", "--original", "unused"],
        ["--computer", "window", "--list-versions"],
        ["--computer", "desktop", "--verify-format", "png"],
        ["--computer", "window", "--copy-target", "unused"],
    ],
)
def test_invalid_flags_do_not_start_an_interactive_session(monkeypatch, options, capsys):
    monkeypatch.setattr(sys, "argv", ["desktop", "--guided-export", "json", *options])
    with pytest.raises(SystemExit) as error:
        main()
    assert error.value.code == 2 and "副本引导" in capsys.readouterr().err


@pytest.mark.parametrize("kind", ["field", "window", "desktop"])
def test_sharing_needs_a_live_desktop_before_asking_for_pairing(monkeypatch, capsys, kind):
    argv = ["desktop", "--url", "https://ling.example", "--computer", kind]
    monkeypatch.setattr(sys, "argv", argv)
    monkeypatch.setattr(cli, "sys", SimpleNamespace(platform="win32", stderr=sys.stderr))
    monkeypatch.delenv("LING_DESKTOP_TOKEN", raising=False)
    monkeypatch.setattr(windows, "WindowsNotepad", lambda: SimpleNamespace(ready=lambda: False))
    monkeypatch.setattr(cli.getpass, "getpass", lambda _: pytest.fail("asked for pairing"))
    with pytest.raises(SystemExit) as error:
        main()
    assert error.value.code == 2 and "未锁屏的 Windows 交互桌面" in capsys.readouterr().err

    calls = []
    monkeypatch.setattr(windows, "WindowsNotepad", lambda: SimpleNamespace(ready=lambda: True))
    monkeypatch.setattr(cli.getpass, "getpass", lambda _: "t" * 43)
    monkeypatch.setattr(cli, "_computer", lambda url, token, args: calls.append(args.computer))
    assert main() == 0 and calls == [kind]


def test_lock_while_pairing_prevents_guided_file_selection(monkeypatch, capsys):
    argv = ["desktop", "--url", "https://ling.example", "--computer", "window"]
    monkeypatch.setattr(sys, "argv", [*argv, "--guided-export", "json"])
    monkeypatch.setattr(cli, "sys", SimpleNamespace(platform="win32", stderr=sys.stderr))
    states = iter([True, False])
    monkeypatch.setattr(
        windows, "WindowsNotepad", lambda: SimpleNamespace(ready=lambda: next(states))
    )
    monkeypatch.setenv("LING_DESKTOP_TOKEN", "t" * 43)
    monkeypatch.setattr(Export, "ask", lambda *args: pytest.fail("prepared files"))
    assert main() == 1 and "未锁屏的 Windows 交互桌面" in capsys.readouterr().err


def test_guided_sharing_must_include_artifact_verification():
    payload = dict(
        scope_ref="window", label="地图", kind="window", actions=["invoke"], guarded_copy=True
    )
    with pytest.raises(ValueError):
        c.Scope(**payload)
    assert c.Scope(**payload, artifact="png").guarded_copy


@pytest.mark.skipif(sys.platform != "win32", reason="Windows sharing modes")
@pytest.mark.parametrize("keep", [False, True])
def test_native_handle_prevents_autosave_and_replacement_until_exit(plan, monkeypatch, keep):
    if keep:
        plan = replace(plan, project=plan.original.parent / "历史")
    monkeypatch.setattr("builtins.input", lambda _: "")
    before = plan.original.read_bytes()
    with plan.prepare() as witness:
        assert plan.draft.read_bytes() == before == plan.original.read_bytes()
        assert not os.path.samefile(plan.original, plan.draft)
        assert witness.read("job").output == "missing"
        assert bool(witness.project) == keep
        other = plan.original.with_name("应用临时稿.txt")
        other.write_bytes(b"unrelated")
        with pytest.raises(PermissionError):
            plan.original.write_bytes(b"autosave")
        with pytest.raises(PermissionError):
            os.replace(other, plan.original)
        with pytest.raises(PermissionError):
            plan.original.unlink()
        plan.draft.write_bytes(b"edited")
        plan.output.write_bytes(b'{"west":1}')
        view = witness.read("job")
        assert view.original == "same" and view.output == "ready"
        if keep:
            assert witness.read("job", view.version_ref).saved.number == 2
        assert plan.original.read_bytes() == before
    assert plan.draft.read_bytes() == b"edited"
    plan.original.write_bytes(b"available")
    assert plan.original.read_bytes() == b"available"


@pytest.mark.skipif(sys.platform != "win32", reason="Windows sharing modes")
def test_native_handle_is_released_on_cancellation_and_busy_source_is_refused(plan, monkeypatch):
    with plan.original.open("r+b"), pytest.raises(OSError), plan.prepare():
        pytest.fail("source was open for writing")
    assert not plan.draft.exists()

    def cancel(_):
        raise KeyboardInterrupt

    monkeypatch.setattr("builtins.input", cancel)
    with pytest.raises(KeyboardInterrupt), plan.prepare():
        pytest.fail("cancelled before selection")
    assert plan.original.read_bytes() == plan.draft.read_bytes()
    plan.original.write_bytes(b"available")
