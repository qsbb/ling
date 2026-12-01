import errno
import hashlib
import json
import os
import subprocess
import sys
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

import pytest
from deploy.web_release import read_active_release, rollback, stage_and_switch

_MANIFEST_SCRIPT = Path(__file__).resolve().parents[2] / "deploy/web_manifest.py"
_ASSET = "assets/app-abc12345.js"
_NEXT_ASSET = "assets/app-def67890.js"


def _deny_links(monkeypatch):
    def deny(*args, **kwargs):
        raise OSError(errno.EPERM, "symlink privilege unavailable")

    monkeypatch.setattr(Path, "symlink_to", deny)


def _require_links(tmp_path):
    link = tmp_path / "link-probe"
    try:
        link.symlink_to(tmp_path, target_is_directory=True)
    except (OSError, NotImplementedError) as exc:
        pytest.skip(f"Directory symlinks are unavailable: {exc}")
    link.unlink()


@pytest.fixture(params=["links", "directories"])
def web_root(request, monkeypatch, tmp_path):
    if request.param == "links":
        _require_links(tmp_path)
    else:
        _deny_links(monkeypatch)
    return tmp_path / "web"


def _bundle(tmp_path, name, files=None, **fields):
    directory = tmp_path / name
    directory.mkdir()
    if files is None:
        files = {"index.html": name.encode(), _ASSET: b"first chunk"}
    for relative, content in files.items():
        path = directory / relative
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(content)
    _write_manifest(
        directory,
        {
            "schema": 1,
            "release_id": name,
            "dist_files": {
                relative: hashlib.sha256(content).hexdigest() for relative, content in files.items()
            },
            **fields,
        },
    )
    return directory


def _write_manifest(directory, data):
    (directory / "web_manifest.json").write_text(json.dumps(data), encoding="utf-8")


def _read_manifest(directory):
    return json.loads((directory / "web_manifest.json").read_text(encoding="utf-8"))


def test_switch_retry_and_bidirectional_rollback_preserve_fingerprinted_assets(tmp_path, web_root):
    first = _bundle(
        tmp_path,
        "web-a",
        {"index.html": b"first", _ASSET: b"old chunk", "assets/config.js": b"old config"},
    )
    (first / "extra.js").write_bytes(b"not declared")
    second = _bundle(tmp_path, "web-b", {"index.html": b"second", _NEXT_ASSET: b"new chunk"})
    assert read_active_release(web_root) == {"current": None, "previous": None, "manifest": None}

    a = stage_and_switch(first, web_root)
    assert a["current"] == "web-a"
    assert a["previous"] is None
    assert a["manifest"] == {
        "schema": 1,
        "release_id": "web-a",
        "sha256": hashlib.sha256((first / "web_manifest.json").read_bytes()).hexdigest(),
        "file_count": 3,
        "requires_api_min": None,
    }
    assert not (web_root / "current/extra.js").exists()
    with pytest.raises(ValueError, match="No previous"):
        rollback(web_root)

    b = stage_and_switch(second, web_root)
    assert (b["current"], b["previous"]) == ("web-b", "web-a")
    assert stage_and_switch(second, web_root) == b
    assert read_active_release(web_root) == b
    assert (web_root / "previous/index.html").read_bytes() == b"first"
    assert (web_root / "current/index.html").read_bytes() == b"second"
    assert (web_root / "current" / _ASSET).read_bytes() == b"old chunk"
    assert (web_root / "releases/web-b" / _ASSET).read_bytes() == b"old chunk"
    assert not (web_root / "current/assets/config.js").exists()
    if (web_root / "current.json").exists():
        assert not (web_root / "current").is_symlink()
        assert json.loads((web_root / "current.json").read_text(encoding="utf-8")) == {
            "current": "web-b",
            "previous": "web-a",
        }
    else:
        assert (web_root / "current").is_symlink()
        assert (web_root / "current").readlink() == Path("releases/web-b")

    rolled_back = rollback(web_root)
    assert rolled_back == {**a, "previous": "web-b"}
    assert read_active_release(web_root) == rolled_back
    assert (web_root / "current/index.html").read_bytes() == b"first"
    assert (web_root / "current" / _NEXT_ASSET).read_bytes() == b"new chunk"
    assert (web_root / "previous/index.html").read_bytes() == b"second"
    assert rollback(web_root) == b


def test_windows_fallback_commits_both_ids_in_one_file(tmp_path, monkeypatch):
    _deny_links(monkeypatch)
    root = tmp_path / "web"
    first = stage_and_switch(_bundle(tmp_path, "web-a"), root)
    assert (root / "current").is_dir() and not (root / "current").is_symlink()
    assert json.loads((root / "current.json").read_text(encoding="utf-8")) == {
        "current": first["current"],
        "previous": None,
    }
    second = stage_and_switch(_bundle(tmp_path, "web-b"), root)
    assert json.loads((root / "current.json").read_text(encoding="utf-8")) == {
        "current": second["current"],
        "previous": second["previous"],
    }
    assert rollback(root) == {**first, "previous": second["current"]}


def test_native_concurrent_publications_keep_a_consistent_pair(tmp_path):
    root = tmp_path / "web"
    root.mkdir()
    assert read_active_release(root)["current"] is None
    assert list(root.iterdir()) == []
    first = _bundle(tmp_path, "web-a")
    second = _bundle(tmp_path, "web-b")
    with ThreadPoolExecutor(max_workers=2) as workers:
        one = workers.submit(stage_and_switch, first, root)
        two = workers.submit(stage_and_switch, second, root)
        results = [one.result(), two.result()]
    active = read_active_release(root)
    assert active in results
    assert {active["current"], active["previous"]} == {"web-a", "web-b"}
    for name in ("current", "previous"):
        assert (root / name / "index.html").read_text(encoding="utf-8") == active[name]


def test_fallback_same_release_retry_leaves_healthy_mirrors_in_place(tmp_path, monkeypatch):
    _deny_links(monkeypatch)
    root = tmp_path / "web"
    stage_and_switch(_bundle(tmp_path, "web-a"), root)
    incoming = _bundle(tmp_path, "web-b")
    active = stage_and_switch(incoming, root)

    def reject_republish(*args):
        pytest.fail("A same-release retry should not republish a healthy directory or pointer")

    monkeypatch.setattr(os, "replace", reject_republish)
    assert stage_and_switch(incoming, root) == active


@pytest.mark.parametrize(
    ("defect", "message"),
    [
        ("bad-hash", "SHA-256 mismatch"),
        ("malformed-hash", "Invalid SHA-256"),
        ("unlisted-index", "must list index.html"),
        ("missing-index", "missing a regular file: index.html"),
        ("escape", "Invalid Web asset path"),
        ("windows-path", "Invalid Web asset path"),
        ("case-collision", "Duplicate Web asset path"),
        ("unsafe-id", "Invalid Web release ID"),
        ("unsupported-schema", "Unsupported Web manifest schema"),
    ],
)
def test_bundle_verification_failure_never_changes_active_release(
    tmp_path, monkeypatch, defect, message
):
    _deny_links(monkeypatch)
    root = tmp_path / "web"
    active = stage_and_switch(_bundle(tmp_path, "web-a"), root)
    incoming = _bundle(tmp_path, "web-b")
    manifest = _read_manifest(incoming)
    files = manifest["dist_files"]
    match defect:
        case "bad-hash":
            (incoming / _ASSET).write_bytes(b"tampered")
        case "malformed-hash":
            files[_ASSET] = "g" * 64
        case "unlisted-index":
            del files["index.html"]
        case "missing-index":
            (incoming / "index.html").unlink()
        case "escape":
            files["../index.html"] = files["index.html"]
        case "windows-path":
            files[r"assets\app.js"] = files[_ASSET]
        case "case-collision":
            files["Index.html"] = files["index.html"]
        case "unsafe-id":
            manifest["release_id"] = "../outside"
        case "unsupported-schema":
            manifest["schema"] = True
    _write_manifest(incoming, manifest)

    with pytest.raises(ValueError, match=message):
        stage_and_switch(incoming, root)
    assert read_active_release(root) == active
    assert (root / "current/index.html").read_bytes() == b"web-a"
    assert {path.name for path in (root / "releases").iterdir()} == {"web-a"}


def test_bundle_cannot_list_asset_through_symlink(tmp_path, monkeypatch):
    _require_links(tmp_path)
    incoming = _bundle(tmp_path, "web-a")
    (incoming / "assets").rename(tmp_path / "outside")
    (incoming / "assets").symlink_to(tmp_path / "outside", target_is_directory=True)
    _deny_links(monkeypatch)
    with pytest.raises(ValueError, match="contains a link"):
        stage_and_switch(incoming, tmp_path / "web")


def test_api_minimum_requires_compatible_known_contract(tmp_path, monkeypatch):
    _deny_links(monkeypatch)
    root = tmp_path / "web"
    active = stage_and_switch(_bundle(tmp_path, "web-a"), root)
    incoming = _bundle(tmp_path, "web-b", requires_api_min="1.10.0")
    for contract in (None, "1.2", 1):
        with pytest.raises(ValueError, match="requires API contract"):
            stage_and_switch(incoming, root, api_contract=contract)
        assert read_active_release(root) == active
    with pytest.raises(ValueError, match="contract versions"):
        stage_and_switch(incoming, root, api_contract=True)
    assert (
        stage_and_switch(incoming, root, api_contract="1.10")["manifest"]["requires_api_min"]
        == "1.10.0"
    )
    third = _bundle(tmp_path, "web-c", requires_api_min=2)
    assert stage_and_switch(third, root, api_contract="2.1")["current"] == "web-c"


def test_release_id_is_immutable_and_old_chunks_cannot_be_overwritten(tmp_path, monkeypatch):
    _deny_links(monkeypatch)
    root = tmp_path / "web"
    _bundle(tmp_path, "web-a")
    active = stage_and_switch(tmp_path / "web-a", root)
    duplicate = _bundle(tmp_path, "duplicate", release_id="web-a")
    with pytest.raises(ValueError, match="different manifest"):
        stage_and_switch(duplicate, root)
    existing = tmp_path / "web-a"
    (existing / _ASSET).write_bytes(b"tampered on retry")
    with pytest.raises(ValueError, match="SHA-256 mismatch"):
        stage_and_switch(existing, root)
    changed = _bundle(tmp_path, "web-b", {"index.html": b"next", _ASSET: b"different chunk"})
    with pytest.raises(ValueError, match="Conflicting content"):
        stage_and_switch(changed, root)
    assert read_active_release(root) == active
    assert not (root / "releases/web-b").exists()
    assert (root / "current" / _ASSET).read_bytes() == b"first chunk"


def test_failed_switch_leaves_both_pointers_and_web_directories_unchanged(
    tmp_path, web_root, monkeypatch
):
    stage_and_switch(_bundle(tmp_path, "web-a"), web_root)
    active = stage_and_switch(_bundle(tmp_path, "web-b"), web_root)
    incoming = _bundle(tmp_path, "web-c")
    pointer = web_root / "current.json"
    real_replace = os.replace
    fail_path = pointer if pointer.exists() else web_root / "current"
    observed = []

    def fail_publish(source, destination):
        if Path(destination) == fail_path and not observed:
            if fail_path == pointer:
                assert json.loads(pointer.read_text(encoding="utf-8")) == {
                    "current": "web-b",
                    "previous": "web-a",
                }
            else:
                assert (web_root / "current/index.html").read_bytes() == b"web-b"
            observed.append(True)
            raise OSError("simulated publication failure")
        real_replace(source, destination)

    with monkeypatch.context() as patch:
        patch.setattr(os, "replace", fail_publish)
        with pytest.raises(OSError, match="simulated publication failure"):
            stage_and_switch(incoming, web_root)
    assert observed == [True]
    assert read_active_release(web_root) == active
    assert (web_root / "current/index.html").read_bytes() == b"web-b"
    assert (web_root / "previous/index.html").read_bytes() == b"web-a"
    assert stage_and_switch(incoming, web_root)["current"] == "web-c"


def test_fallback_retry_restores_missing_directory_from_authoritative_pointer(
    tmp_path, monkeypatch
):
    _deny_links(monkeypatch)
    root = tmp_path / "web"
    stage_and_switch(_bundle(tmp_path, "web-a"), root)
    incoming = _bundle(tmp_path, "web-b")
    active = stage_and_switch(incoming, root)
    (root / "current").rename(tmp_path / "interrupted-switch")
    assert read_active_release(root) == active
    assert stage_and_switch(incoming, root) == active
    assert (root / "current/index.html").read_bytes() == b"web-b"


def test_rollback_checks_target_bytes_before_switching(tmp_path, monkeypatch):
    _deny_links(monkeypatch)
    root = tmp_path / "web"
    stage_and_switch(_bundle(tmp_path, "web-a"), root)
    active = stage_and_switch(_bundle(tmp_path, "web-b"), root)
    (root / "releases/web-a/index.html").write_bytes(b"corrupted")
    with pytest.raises(ValueError, match="SHA-256 mismatch"):
        rollback(root)
    assert read_active_release(root) == active
    assert (root / "current/index.html").read_bytes() == b"web-b"


@pytest.fixture
def manifest_cli(tmp_path):
    web = tmp_path / "clients/web-console"
    for relative in (
        "package.json",
        "pnpm-lock.yaml",
        "index.html",
        "tsconfig.json",
        "vite.config.ts",
        "src/App.tsx",
        "public/robots.txt",
    ):
        path = web / relative
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(relative, encoding="utf-8")
    dist = tmp_path / "dist"
    dist.mkdir()
    (dist / "index.html").write_text("web", encoding="utf-8")
    (dist / "app.js").write_text("asset", encoding="utf-8")

    def run(mode):
        return subprocess.run(
            [
                sys.executable,
                str(_MANIFEST_SCRIPT),
                mode,
                str(tmp_path),
                "clients/web-console",
                str(dist),
                "web_manifest.json",
            ],
            capture_output=True,
            encoding="utf-8",
            check=False,
        )

    return web, dist, run


def test_manifest_cli_is_independent_of_backend_inputs(tmp_path, manifest_cli, monkeypatch):
    _, dist, run = manifest_cli

    # Populate every old input so the backend-coupled implementation can create a baseline.
    backend = [
        "README.md",
        "pyproject.toml",
        "alembic.ini",
        "deploy/Dockerfile.api",
        "deploy/configure_apt_mirror.py",
        "deploy/entrypoint.sh",
        "deploy/requirements.runtime.lock",
        "src/ling/app.py",
        "connectors/bridge.py",
        "migrations/001.py",
    ]
    for relative in backend:
        path = tmp_path / relative
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text("before", encoding="utf-8")
    created = run("create")
    assert created.returncode == 0, created.stderr
    original = (dist / "web_manifest.json").read_bytes()
    for relative in backend:
        (tmp_path / relative).write_text("after", encoding="utf-8")
    verified = run("verify")
    assert verified.returncode == 0, verified.stderr
    recreated = run("create")
    assert recreated.returncode == 0, recreated.stderr
    assert (dist / "web_manifest.json").read_bytes() == original
    assert set(_read_manifest(dist)["release_inputs"]) == {
        "package.json",
        "pnpm-lock.yaml",
        "index.html",
        "tsconfig.json",
        "vite.config.ts",
        "src/App.tsx",
        "public/robots.txt",
    }
    _deny_links(monkeypatch)
    release = stage_and_switch(dist, tmp_path / "web")
    assert release["current"] == hashlib.sha256(original).hexdigest()


@pytest.mark.parametrize("frontend_input", ["src/App.tsx", "pnpm-lock.yaml", "public/robots.txt"])
def test_manifest_cli_detects_frontend_changes_without_backend_checkout(
    manifest_cli, frontend_input
):
    web, dist, run = manifest_cli
    created = run("create")
    assert created.returncode == 0, created.stderr
    legacy = _read_manifest(dist)
    legacy["release_inputs"]["backend/README.md"] = hashlib.sha256(b"old backend").hexdigest()
    _write_manifest(dist, legacy)
    verified = run("verify")
    assert verified.returncode == 0, verified.stderr
    (web / frontend_input).write_text("new input", encoding="utf-8")
    rejected = run("verify")
    assert rejected.returncode == 1
    assert "不是同一发布版本" in rejected.stderr
