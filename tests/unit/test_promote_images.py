"""在内存中模拟 Buildx 与 GitHub，校验发布顺序与断点恢复。"""

import hashlib
import json
import subprocess

import pytest
from scripts import promote_images as publish

API = publish.API
UPDATER = publish.UPDATER
SHA = "a" * 40
VERSION = "1.10.0"
TAG = "v" + VERSION


def digest(data):
    return "sha256:" + hashlib.sha256(data).hexdigest()


class Registry:
    def __init__(self):
        self.raw = {}
        self.config = {}
        self.arch = {}
        self.writes = []
        self.fail = None
        self.corrupt = None

    def add(self, image, version=VERSION, platforms=("amd64", "arm64")):
        manifests = []
        for arch in platforms:
            child = digest((image + arch + version).encode())
            manifests.append({"platform": {"os": "linux", "architecture": arch}, "digest": child})
            self.arch[f"{image}@{child}"] = arch
            self.config[f"{image}@{child}"] = {
                "org.opencontainers.image.version": version,
                "org.opencontainers.image.source": "https://github.com/qsbb/ling",
                "org.opencontainers.image.revision": SHA,
            }
        raw = json.dumps({"manifests": manifests}).encode()
        self.raw[f"{image}@{digest(raw)}"] = raw
        return digest(raw)

    def imagetools(self, *args):
        if args[:2] == ("inspect", "--raw"):
            ref = args[2]
            if ref in self.raw:
                return self.raw[ref]
            error = "denied" if self.fail == ref else "not found"
            raise subprocess.CalledProcessError(1, args, stderr=f"ERROR: {ref}: {error}".encode())
        if args[:3] == ("inspect", "--format", "{{json .Image}}"):
            return json.dumps(
                {
                    "architecture": self.arch[args[3]],
                    "os": "linux",
                    "config": {"Labels": self.config[args[3]]},
                }
            ).encode()
        assert args[:2] == ("create", "--tag")
        target, source = args[2:]
        assert "@sha256:" in source
        self.writes.append(target)
        self.raw[target] = self.raw[source] + (b" " if target == self.corrupt else b"")
        return b""


@pytest.fixture
def registry(monkeypatch):
    reg = Registry()
    monkeypatch.setattr(publish, "imagetools", reg.imagetools)

    def remote(path):
        assert path == f"commits/refs/tags/{TAG}"
        return json.dumps({"sha": SHA}).encode()

    monkeypatch.setattr(publish, "github", remote)
    return reg


def test_promote_by_digest_can_resume_without_rewriting_tags(registry):
    api, updater = registry.add(API), registry.add(UPDATER)
    prior = registry.add(API, "1.9.0")
    registry.raw[API + ":latest"] = registry.raw[f"{API}@{prior}"]
    publish.promote(VERSION, SHA, api, updater)
    assert registry.writes == [f"{UPDATER}:{TAG}", f"{API}:{TAG}", API + ":latest"]
    assert digest(registry.raw[API + ":latest"]) == api
    assert digest(registry.raw[f"{UPDATER}:{TAG}"]) == updater
    registry.writes.clear()
    publish.promote(VERSION, SHA, api, updater)
    assert registry.writes == []
    del registry.raw[API + ":" + TAG]
    publish.promote(VERSION, SHA, api, updater)
    assert registry.writes == [API + ":" + TAG]


def test_older_run_does_not_roll_latest_back(registry):
    future = registry.add(API, "1.11.0")
    registry.raw[API + ":latest"] = registry.raw[f"{API}@{future}"]
    publish.promote(VERSION, SHA, registry.add(API), registry.add(UPDATER))
    assert registry.writes == [f"{UPDATER}:{TAG}", f"{API}:{TAG}"]
    assert digest(registry.raw[API + ":latest"]) == future


@pytest.mark.parametrize(
    "defect",
    [
        "moved",
        "other-version",
        "digest",
        "auth",
        "arm-label",
        "duplicate",
        "missing",
        "unknown-latest",
        "same-version-different-latest",
        "no-updater",
    ],
)
def test_every_preflight_failure_blocks_all_writes(registry, monkeypatch, defect):
    api, updater = registry.add(API), registry.add(UPDATER)
    if defect == "moved":
        monkeypatch.setattr(publish, "github", lambda _: b'{"sha":"other"}')
    if defect == "other-version":
        registry.raw[API + ":" + TAG] = registry.raw[f"{API}@{registry.add(API, '1.9.0')}"]
    if defect == "digest":
        registry.raw[f"{API}@{api}"] += b" "
    if defect == "auth":
        registry.fail = API + ":" + TAG
    if defect == "arm-label":
        child = json.loads(registry.raw[f"{API}@{api}"])["manifests"][1]["digest"]
        registry.config[f"{API}@{child}"]["org.opencontainers.image.revision"] = "b" * 40
    if defect == "duplicate":
        api = registry.add(API, platforms=("amd64", "amd64"))
    if defect == "missing":
        api = registry.add(API, platforms=("arm64",))
    if defect == "unknown-latest":
        registry.fail = API + ":latest"
    if defect == "same-version-different-latest":
        registry.raw[API + ":latest"] = registry.raw[f"{API}@{api}"] + b" "
    if defect == "no-updater":
        del registry.raw[f"{UPDATER}@{updater}"]
    with pytest.raises(ValueError):
        publish.promote(VERSION, SHA, api, updater)
    assert registry.writes == []


def test_incorrect_readback_stops_before_exposing_api(registry):
    registry.corrupt = UPDATER + ":" + TAG
    with pytest.raises(ValueError, match="回读"):
        publish.promote(VERSION, SHA, registry.add(API), registry.add(UPDATER))
    assert registry.writes == [UPDATER + ":" + TAG]


@pytest.mark.parametrize("case", ["wrong-platform", "same-child", "mixed-latest"])
def test_check_child_images_before_any_tag_write(registry, case):
    api, updater = registry.add(API), registry.add(UPDATER)
    manifest = json.loads(registry.raw[f"{API}@{api}"])
    first, second = manifest["manifests"]
    if case == "wrong-platform":
        registry.arch[API + "@" + second["digest"]] = "amd64"
    elif case == "same-child":
        second["digest"] = first["digest"]
        raw = json.dumps(manifest).encode()
        api = digest(raw)
        registry.raw[f"{API}@{api}"] = raw
    else:
        current = registry.add(API, "1.9.0")
        raw = registry.raw[f"{API}@{current}"]
        registry.raw[API + ":latest"] = raw
        second = json.loads(raw)["manifests"][1]
        registry.config[API + "@" + second["digest"]]["org.opencontainers.image.version"] = "2.0.0"
    with pytest.raises(ValueError):
        publish.promote(VERSION, SHA, api, updater)
    assert not registry.writes


def test_moving_git_tag_between_writes_blocks_api(registry, monkeypatch):
    def moved(_):
        return json.dumps({"sha": "moved" if registry.writes else SHA}).encode()

    monkeypatch.setattr(publish, "github", moved)
    with pytest.raises(ValueError, match="tag"):
        publish.promote(VERSION, SHA, registry.add(API), registry.add(UPDATER))
    assert registry.writes == [UPDATER + ":" + TAG]
