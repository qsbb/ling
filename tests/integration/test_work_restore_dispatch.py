"""An offline work restore must start exactly one receiver in the backup image."""

import json
import os
import subprocess
import sys

import pytest
from deploy.backup import restore_full


def _entry(root, module, source):
    parts = module.split(".")
    for part in parts[:-1]:
        root = root / part
        root.mkdir(exist_ok=True)
        (root / "__init__.py").touch()
    (root / f"{parts[-1]}.py").write_text(source, encoding="utf-8")


def _sink(name):
    return f"""import sys
from pathlib import Path

assert len(sys.argv) == 1
with Path("started").open("a") as out:
    print("{name}", file=out)
Path("received").write_bytes(sys.stdin.buffer.read())
"""


@pytest.mark.parametrize("case", [
    "new", "old", "old_leaf", "both",
    "parent_import_failure", "load_failure", "internal_import_failure", "runtime_failure",
])
def test_isolated_backup_dispatches_only_once(tmp_path, monkeypatch, case):
    old = "ling.domains.work.restore"
    new = "ling.kernel.work.restore"
    if case != "new":
        _entry(tmp_path, old, _sink("old"))
    if case == "old_leaf":
        _entry(tmp_path, "ling.kernel.work.other", "")
    elif case != "old":
        source = _sink("new")
        if case == "runtime_failure":
            source += 'raise RuntimeError("failed after reading the request")\n'
        elif case == "internal_import_failure":
            source = "import missing_restore_dependency\n"
        elif case == "load_failure":
            source = "invalid Python!\n"
        _entry(tmp_path, new, source)
        if case == "parent_import_failure":
            (tmp_path / "ling/kernel/work/__init__.py").write_text("import missing_parent_dependency\n")
    marker = "marker-'with spaces-中文"
    request = {marker: {"actor": "role", "revision": 3, "state": "cancelled"}}
    invocations = []

    class Original:
        def run(self, *args):
            if "to_regclass" in args[-1]:
                return "f" if "idempotency_keys" in args[-1] else "t"
            return json.dumps(request)

    def docker(*args, source=None, **kwargs):
        if args[0] == "exec":
            return "t"
        assert args[0] == "run" and "--pull" in args and "never" in args
        assert "container:isolated" in args and "--entrypoint" in args and "old-image" in args
        assert marker not in str(args)
        invocations.append(source.read_bytes())
        assert json.loads(invocations[-1]) == request
        subprocess.run(
            [sys.executable, *args[args.index("old-image") + 1:]], cwd=tmp_path, input=invocations[-1],
            capture_output=True, check=True, timeout=10,
            env={"PATH": os.defpath, "PYTHONDONTWRITEBYTECODE": "1"},
        )

    monkeypatch.setattr(restore_full, "docker", docker)
    params = ("isolated", tmp_path, "old-image", {"POSTGRES_PASSWORD": "fixture"}, Original())
    if case.endswith("failure"):
        with pytest.raises(subprocess.CalledProcessError) as error:
            restore_full.quarantine_work(*params)
        cause = {
            "parent_import_failure": b"missing_parent_dependency",
            "load_failure": b"SyntaxError", "internal_import_failure": b"missing_restore_dependency",
            "runtime_failure": b"failed after reading the request",
        }
        assert cause[case] in error.value.stderr
    else:
        restore_full.quarantine_work(*params)

    assert len(invocations) == 1
    if case in {"load_failure", "internal_import_failure", "parent_import_failure"}:
        assert not (tmp_path / "started").exists()
    else:
        expected = "old" if case.startswith("old") else "new"
        assert (tmp_path / "started").read_text().splitlines() == [expected]
        assert (tmp_path / "received").read_bytes() == invocations[0]
