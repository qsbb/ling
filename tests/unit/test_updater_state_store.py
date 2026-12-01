import errno
import json
import os
from concurrent.futures import ThreadPoolExecutor
from datetime import UTC, datetime
from pathlib import Path

import pytest
from deploy.updater.state_store import StateStore

_STAMP = "2026-12-01T10:00:00+00:00"
_WEB_A = "sha256:" + "a" * 64
_WEB_B = "sha256:" + "b" * 64
_BACKEND = "sha256:" + "c" * 64


def test_components_round_trip_independently_and_leave_env_untouched(tmp_path):
    env_file = tmp_path / ".env"
    env_file.write_bytes(b"LING_WEB_IMAGE=example/web\r\n")
    store = StateStore(tmp_path)
    assert store.read("web") is None
    assert store.read("backend") is None

    original = store.write("web", _WEB_A, updated_at=_STAMP)
    assert original == {
        "component": "web",
        "active_digest": _WEB_A,
        "previous_digest": None,
        "updated_at": _STAMP,
    }
    backend = store.write("backend", _BACKEND)
    assert datetime.fromisoformat(backend["updated_at"]).tzinfo == UTC
    assert backend["component"] == "backend"
    assert backend["active_digest"] == _BACKEND
    assert backend["previous_digest"] is None
    backend_bytes = (tmp_path / "backend.json").read_bytes()

    applied = store.write("web", _WEB_B, _WEB_A, updated_at=_STAMP)
    reopened = StateStore(tmp_path)
    assert (
        reopened.read("web")
        == applied
        == {
            **original,
            "active_digest": _WEB_B,
            "previous_digest": _WEB_A,
        }
    )
    assert reopened.read("backend") == backend
    assert (tmp_path / "backend.json").read_bytes() == backend_bytes
    assert env_file.read_bytes() == b"LING_WEB_IMAGE=example/web\r\n"
    assert {path.name for path in tmp_path.iterdir()} == {".env", "web.json", "backend.json"}


def test_write_flushes_same_directory_temp_file_before_atomic_replace(tmp_path, monkeypatch):
    state_dir = tmp_path / "nested" / "state"
    store = StateStore(state_dir)
    before = store.write("web", _WEB_A, updated_at=_STAMP)
    destination = state_dir / "web.json"
    old_bytes = destination.read_bytes()
    events = []
    real_replace = os.replace
    real_fsync = os.fsync

    def observe_fsync(descriptor):
        events.append("fsync")
        real_fsync(descriptor)

    def observe_replace(source, target):
        assert events == ["fsync"]
        assert Path(source).parent == state_dir
        assert Path(source) != Path(target) == destination
        assert destination.read_bytes() == old_bytes
        assert store.read("web") == before
        assert json.loads(Path(source).read_bytes()) == {
            **before,
            "active_digest": _WEB_B,
            "previous_digest": _WEB_A,
        }
        events.append("replace")
        real_replace(source, target)

    monkeypatch.setattr(os, "fsync", observe_fsync)
    monkeypatch.setattr(os, "replace", observe_replace)
    assert store.read("web") == before
    after = store.write("web", _WEB_B, _WEB_A, updated_at=_STAMP)
    assert events[:2] == ["fsync", "replace"]
    assert store.read("web") == after
    assert list(state_dir.iterdir()) == [destination]


@pytest.mark.parametrize("operation", ["fsync", "replace"])
def test_failed_write_preserves_old_snapshot_and_cleans_temp(tmp_path, monkeypatch, operation):
    store = StateStore(tmp_path)
    before = store.write("web", _WEB_A, updated_at=_STAMP)
    destination = tmp_path / "web.json"

    def fail(*args):
        raise OSError(errno.ENOSPC, "simulated persistence failure")

    with monkeypatch.context() as patch:
        patch.setattr(os, operation, fail)
        with pytest.raises(OSError, match="simulated persistence failure"):
            store.write("web", _WEB_B, _WEB_A, updated_at=_STAMP)
    assert store.read("web") == json.loads(destination.read_bytes()) == before
    assert list(tmp_path.iterdir()) == [destination]
    assert store.write("web", _WEB_B, _WEB_A)["active_digest"] == _WEB_B


def test_failed_first_write_keeps_state_absent(tmp_path, monkeypatch):
    store = StateStore(tmp_path)

    def fail(*args):
        raise OSError("first replace failed")

    monkeypatch.setattr(os, "replace", fail)
    with pytest.raises(OSError, match="first replace failed"):
        store.write("backend", _BACKEND)
    assert store.read("backend") is None
    assert list(tmp_path.iterdir()) == []


@pytest.mark.parametrize(
    "content",
    [
        "not JSON",
        json.dumps(
            {
                "component": "backend",
                "active_digest": _WEB_A,
                "previous_digest": None,
                "updated_at": _STAMP,
            }
        ),
        json.dumps({"component": "web", "active_digest": _WEB_A, "updated_at": _STAMP}),
        json.dumps(
            {
                "component": "web",
                "active_digest": None,
                "previous_digest": None,
                "updated_at": _STAMP,
            }
        ),
        json.dumps(
            {
                "component": "web",
                "active_digest": _WEB_A,
                "previous_digest": False,
                "updated_at": _STAMP,
            }
        ),
    ],
)
def test_corrupt_state_is_distinct_from_absent_state(tmp_path, content):
    store = StateStore(tmp_path)
    assert store.read("web") is None
    (tmp_path / "web.json").write_text(content, encoding="utf-8")
    with pytest.raises(ValueError):
        store.read("web")


def test_invalid_component_and_invalid_values_fail_before_writing(tmp_path):
    store = StateStore(tmp_path)
    with pytest.raises(ValueError, match="Unknown updater component"):
        store.write("../web", _WEB_A)
    with pytest.raises(ValueError, match="active_digest"):
        store.write("web", "")
    with pytest.raises(ValueError, match="previous_digest"):
        store.write("web", _WEB_A, " ")
    with pytest.raises(ValueError, match="updated_at"):
        store.write("web", _WEB_A, updated_at="2026-12-01T10:00:00")
    assert not list(tmp_path.iterdir())


def test_concurrent_component_writes_keep_complete_independent_snapshots(tmp_path):
    store = StateStore(tmp_path)
    with ThreadPoolExecutor(max_workers=2) as workers:
        web = workers.submit(store.write, "web", _WEB_B, _WEB_A)
        backend = workers.submit(store.write, "backend", _BACKEND)
        assert web.result() == store.read("web")
        assert backend.result() == store.read("backend")
