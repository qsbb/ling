"""The backup image owns its receiver. A failed receiver must never trigger a second one."""

import json
import os
import subprocess
import sys

import pytest
from deploy.backup import restore_full


@pytest.mark.parametrize("image", ["legacy", "current", "both", "failure"])
def test_restore_privacy_selects_receiver_before_stdin_is_consumed(tmp_path, monkeypatch, image):
    receivers = {
        "legacy": "ling/domains/memory/restore_privacy.py",
        "current": "ling/kernel/restore_privacy.py",
    }
    for name, path in receivers.items():
        if image in receivers and image != name:
            continue
        module = tmp_path / path
        module.parent.mkdir(parents=True, exist_ok=True)
        for folder in module.parents:
            if folder == tmp_path:
                break
            (folder / "__init__.py").touch()
        source = (
            "import sys\n"
            "from pathlib import Path\n"
            "assert len(sys.argv) == 1\n"
            "with Path('called').open('a') as f:\n"
            f"    print('{name}', file=f)\n"
            "Path('payload').write_bytes(sys.stdin.buffer.read())\n"
        )
        if image == "failure" and name == "current":
            source += "raise RuntimeError('failed after reading markers')\n"
        module.write_text(source, encoding="utf-8")

    state = {"generations": {"owner-'fixture": 3}}
    attempts = []

    def docker(*args, source=None, **kwargs):
        if args[0] == "exec":
            assert "memory_source_forget_markers" in args[-1]
            return "t"
        assert args[0] == "run" and "container:isolated" in args and "--pull" in args and "never" in args
        assert "owner-" not in str(args)
        attempts.append(source.read_bytes())
        assert json.loads(attempts[-1]) == state
        subprocess.run(
            [sys.executable, *args[args.index("fixture-image") + 1:]],
            input=attempts[-1], cwd=tmp_path, capture_output=True, check=True, timeout=10,
            env={"PATH": os.defpath, "PYTHONDONTWRITEBYTECODE": "1"},
        )

    monkeypatch.setattr(restore_full, "docker", docker)
    params = ("isolated", tmp_path, "fixture-image", {"POSTGRES_PASSWORD": "fixture"}, state)
    if image == "failure":
        with pytest.raises(subprocess.CalledProcessError) as exc:
            restore_full.replay_memory_privacy(*params)
        assert b"failed after reading markers" in exc.value.stderr
    else:
        restore_full.replay_memory_privacy(*params)

    assert len(attempts) == 1
    assert (tmp_path / "called").read_text().splitlines() == ["legacy" if image == "legacy" else "current"]
    assert (tmp_path / "payload").read_bytes() == attempts[0]
