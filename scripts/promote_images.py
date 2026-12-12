"""按原始多架构摘要发布。只有正式版本的 promote 任务可以执行写入。"""

from __future__ import annotations

import hashlib
import json
import os
import re
import subprocess
from pathlib import Path

from scripts.release_candidate import REPO, check_pair, github, require

API = "ghcr.io/qsbb/ling-api"
UPDATER = "ghcr.io/qsbb/ling-updater"


def imagetools(*args: str) -> bytes:
    return subprocess.check_output(
        ["docker", "buildx", "imagetools", *args], stderr=subprocess.PIPE, timeout=90
    )


def index(ref: str, *, optional: bool = False) -> tuple[str, list[dict]] | None:
    try:
        raw = imagetools("inspect", "--raw", ref)
    except subprocess.CalledProcessError as error:
        # 只有明确的不存在才允许创建标签。限流、超时和鉴权失败均中止。
        message = error.stderr.decode(errors="replace").strip()
        if optional and (message.endswith(f"{ref}: not found") or "MANIFEST_UNKNOWN" in message):
            return None
        raise ValueError(f"无法读取镜像清单 {ref}") from error
    entries = json.loads(raw)["manifests"]
    platforms = sorted((m["platform"]["os"], m["platform"]["architecture"]) for m in entries)
    require(platforms == [("linux", "amd64"), ("linux", "arm64")], f"{ref} 双架构清单不完整")
    require(len({entry["digest"] for entry in entries}) == 2, f"{ref} 平台镜像摘要重复")
    return "sha256:" + hashlib.sha256(raw).hexdigest(), entries


def labels(image: str, entry: dict) -> dict:
    config = json.loads(
        imagetools("inspect", "--format", "{{json .Image}}", f"{image}@{entry['digest']}")
    )
    require(
        all(config.get(key) == entry["platform"][key] for key in ("os", "architecture")),
        f"{image} 子镜像与清单的架构不符",
    )
    return config["config"]["Labels"]


def verify_image(image: str, digest: str, version: str, sha: str) -> None:
    manifest = index(f"{image}@{digest}")
    if manifest is None or manifest[0] != digest:
        raise ValueError(f"{image} 摘要不符")
    for entry in manifest[1]:
        identity = labels(image, entry)
        require(
            identity["org.opencontainers.image.revision"] == sha
            and identity["org.opencontainers.image.source"] == f"https://github.com/{REPO}"
            and identity["org.opencontainers.image.version"] == version,
            f"{image} 的 {entry['platform']['architecture']} 标注与本次发版不符",
        )


def version_key(version: str) -> tuple[int, ...]:
    require(
        re.fullmatch(r"(?:0|[1-9][0-9]*)(?:\.(?:0|[1-9][0-9]*)){2}", version) is not None,
        "版本号不是规范的 X.Y.Z",
    )
    return tuple(map(int, version.split(".")))


def promote(version: str, sha: str, api: str, updater: str) -> None:
    target = version_key(version)
    check_pair(api, updater)
    tag = f"v{version}"
    pending = []
    # 两个源与目标先核对完，再开始写入。中途失败应以同一对摘要重跑。
    for image, digest in ((UPDATER, updater), (API, api)):
        verify_image(image, digest, version, sha)
        existing = index(f"{image}:{tag}", optional=True)
        if existing is None:
            pending.append((image, tag, digest))
        else:
            require(existing[0] == digest, f"拒绝覆盖 {image}:{tag} 已发布的其他摘要")

    latest = index(f"{API}:latest", optional=True)
    if latest is None:
        pending.append((API, "latest", api))
    elif latest[0] != api:
        versions = {
            version_key(labels(API, item)["org.opencontainers.image.version"]) for item in latest[1]
        }
        require(len(versions) == 1, "latest 的平台版本不一致")
        previous = versions.pop()
        require(previous != target, "latest 已指向同版本的其他摘要")
        if previous < target:
            pending.append((API, "latest", api))

    for image, name, digest in pending:
        remote = json.loads(github(f"commits/refs/tags/{tag}"))
        require(remote["sha"] == sha, "远端 tag 已移动，停止发版")
        ref = f"{image}:{name}"
        print(f"发布 {ref} = {digest}", flush=True)
        imagetools("create", "--tag", ref, f"{image}@{digest}")
        after = index(ref)
        require(after is not None and after[0] == digest, f"{ref} 回读摘要不符，停止发版")


if __name__ == "__main__":
    env = os.environ
    require(
        env["GITHUB_EVENT_NAME"] == "push"
        and env["GITHUB_REPOSITORY"] == REPO
        and env["GITHUB_REF_TYPE"] == "tag"
        and env["GITHUB_REF_NAME"].startswith("v"),
        "只允许本仓正式 tag 发版",
    )
    promote(env["GITHUB_REF_NAME"][1:], env["GITHUB_SHA"], env["API_DIGEST"], env["UPDATER_DIGEST"])
    with Path(env["GITHUB_STEP_SUMMARY"]).open("a", encoding="utf-8") as stream:
        print(f"## {env['GITHUB_REF_NAME']} · {env['GITHUB_SHA']}", file=stream)
        for image, key in ((API, "API_DIGEST"), (UPDATER, "UPDATER_DIGEST")):
            print(f"- `{image}@{env[key]}`", file=stream)
