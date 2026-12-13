"""发版预演凭据。只有本仓同提交的完整成功预演可以代替本次构建。"""

from __future__ import annotations

import hashlib
import io
import json
import os
import re
import subprocess
import sys
import zipfile
from datetime import UTC, datetime, timedelta
from pathlib import Path

REPO = "qsbb/ling"
WORKFLOW = ".github/workflows/release.yml"
REQUIRED = {
    "verify",
    "ci / web",
    "mobile / analyze",
    "image",
    "updater-image",
    "candidate",
    *(f"ci / test (py{py}, {group})" for py in ("3.12", "3.13") for group in (1, 2, 3)),
}
DIGEST = re.compile(r"sha256:[0-9a-f]{64}")


def require(condition: bool, message: str) -> None:
    if not condition:
        raise ValueError(message)


def github(path: str) -> bytes:
    # 只使用固定仓库下的 REST 路径，绝不把令牌发给记录中指定的外部地址。
    return subprocess.check_output(["gh", "api", f"repos/{REPO}/{path}"], timeout=30)


def check_pair(api: str, updater: str) -> None:
    require(
        all(DIGEST.fullmatch(d) for d in (api, updater)) and api != updater,
        "两个镜像必须有各自的有效 index digest",
    )


def receipt(sha: str, version: str, run: int, attempt: int, api: str, updater: str) -> dict:
    check_pair(api, updater)
    return dict(
        schema=1, sha=sha, version=version, run=run, attempt=attempt, api=api, updater=updater
    )


def read_receipt(run: int, sha: str, version: str) -> dict:
    entries = json.loads(github(f"actions/runs/{run}/artifacts?per_page=100"))["artifacts"]
    matches = [a for a in entries if a["name"] == f"ling-candidate-{run}-1"]
    require(len(matches) == 1, "缺少唯一的预演凭据")
    item = matches[0]
    owner = item["workflow_run"]
    require(
        not item["expired"]
        and 0 < item["size_in_bytes"] <= 16384
        and owner["id"] == run
        and owner["head_sha"] == sha
        and owner["head_repository_id"] == owner["repository_id"],
        "凭据已过期或来源不符",
    )
    data = github(f"actions/artifacts/{int(item['id'])}/zip")
    require(
        len(data) <= 16384 and "sha256:" + hashlib.sha256(data).hexdigest() == item["digest"],
        "凭据压缩包摘要不符",
    )
    with zipfile.ZipFile(io.BytesIO(data)) as archive:
        require(
            archive.namelist() == ["candidate.json"]
            and archive.getinfo("candidate.json").file_size <= 4096,
            "凭据文件异常",
        )
        record = json.loads(archive.read("candidate.json"))
    expected = receipt(sha, version, run, 1, record["api"], record["updater"])
    require(record == expected, "预演凭据与本次提交或版本不符")
    return expected


def preview_branches(version: str) -> set[str]:
    return {"main", "dev", f"release/v{version}", f"release/v{version}-candidate"}


def find_candidate(sha: str, version: str, current: int) -> dict:
    history = json.loads(github(f"actions/runs?head_sha={sha}&per_page=100"))
    runs = history["workflow_runs"]
    require(history["total_count"] == len(runs), "同提交运行记录不完整")
    active = next(r for r in runs if r["id"] == current)
    require(
        active["path"] == WORKFLOW
        and active["event"] == "push"
        and active["head_sha"] == sha
        and active["head_branch"] == f"v{version}",
        "当前运行不是此版本的正式发版",
    )
    # 不筛选 success，避免越过一次新失败而复用更早的成功。
    previous = [r for r in runs if r["id"] != current and r["workflow_id"] == active["workflow_id"]]
    require(bool(previous), "没有同提交预演")
    selected = max(previous, key=lambda r: r["id"])
    run = selected["id"]
    require(
        selected["event"] == "workflow_dispatch"
        and selected["path"] == WORKFLOW
        and selected["head_sha"] == sha
        and selected["head_branch"] in preview_branches(version)
        and selected["repository"]["full_name"] == selected["head_repository"]["full_name"] == REPO
        and selected["status"] == "completed"
        and selected["conclusion"] == "success"
        and selected["run_attempt"] == 1
        and run < current,
        "最近一次运行不是可信的首次成功预演",
    )
    age = datetime.now(UTC) - datetime.fromisoformat(selected["created_at"])
    require(timedelta(0) <= age <= timedelta(days=1), "预演超过一天")
    for other in runs:
        if (
            other["path"] in (".github/workflows/ci.yml", ".github/workflows/mobile.yml")
            and other["event"] == "push"
            and other["head_branch"] == "main"
        ):
            require(other["conclusion"] == "success", "同提交主线检查尚未通过")
    page = json.loads(github(f"actions/runs/{run}/attempts/1/jobs?per_page=100"))
    jobs = page["jobs"]
    require(len(jobs) == page["total_count"], "预演任务记录不完整")
    passed = [
        j["name"]
        for j in jobs
        if j["status"] == "completed"
        and j["conclusion"] == "success"
        and j["run_id"] == run
        and j["run_attempt"] == 1
        and j["head_sha"] == sha
    ]
    require(
        sorted(passed) == sorted(REQUIRED)
        and len(jobs) == len(REQUIRED) + 2
        and {j["name"] for j in jobs if j["conclusion"] == "skipped"} == {"promote", "release"},
        "预演任务有遗漏、跳过或重复",
    )
    return read_receipt(run, sha, version)


def output(**values: str) -> None:
    with Path(os.environ["GITHUB_OUTPUT"]).open("a", encoding="utf-8") as stream:
        for name, value in values.items():
            print(f"{name}={value}", file=stream)


def plan() -> None:
    env = os.environ
    if env["GITHUB_EVENT_NAME"] == "workflow_dispatch":
        # 必须在持有 packages:write 的镜像任务之前拒绝来源不符的预演。
        require(
            env["GITHUB_REPOSITORY"] == REPO
            and env["GITHUB_WORKFLOW_SHA"] == env["GITHUB_SHA"]
            and env["GITHUB_REF_TYPE"] == "branch"
            and env["GITHUB_REF_NAME"] in preview_branches(env["VERSION"]),
            "请从本仓 main、dev 或对应版本的 release 分支预演",
        )
    if (
        env["GITHUB_EVENT_NAME"] == "push"
        and env["GITHUB_REPOSITORY"] == REPO
        and env["GITHUB_RUN_ATTEMPT"] == "1"
    ):
        try:
            proof = find_candidate(env["GITHUB_SHA"], env["VERSION"], int(env["GITHUB_RUN_ID"]))
        except (
            OSError,
            subprocess.SubprocessError,
            ValueError,
            KeyError,
            TypeError,
            StopIteration,
            zipfile.BadZipFile,
            RuntimeError,
            AttributeError,
        ) as error:
            print(
                f"无法复用预演，执行完整验证。{type(error).__name__} "
                f"{error if type(error) is ValueError else ''}"
            )
        else:
            print(f"复用同提交的成功预演 {proof['run']}")
            output(
                mode="reuse", api=proof["api"], updater=proof["updater"], source=str(proof["run"])
            )
            return
    output(mode="build")


def collect() -> None:
    env = os.environ
    needs = json.loads(env["NEEDS"])
    verify = needs["verify"]
    require(verify["result"] == "success", "版本验证未通过")
    info = verify["outputs"]
    results = [needs[j]["result"] for j in ("ci", "mobile", "image", "updater-image")]
    if info["mode"] == "reuse":
        require(
            env["GITHUB_EVENT_NAME"] == "push"
            and results == ["skipped"] * 4
            and info["source"].isdigit(),
            "复用路径异常",
        )
        api, updater = info["api"], info["updater"]
        check_pair(api, updater)
        print(f"已验证的候选来自运行 {info['source']}")
    else:
        require(info["mode"] == "build" and results == ["success"] * 4, "构建或测试未全部通过")
        api = needs["image"]["outputs"]["digest"]
        updater = needs["updater-image"]["outputs"]["digest"]
        record = receipt(
            env["GITHUB_SHA"],
            info["version"],
            int(env["GITHUB_RUN_ID"]),
            int(env["GITHUB_RUN_ATTEMPT"]),
            api,
            updater,
        )
        if env["GITHUB_EVENT_NAME"] == "workflow_dispatch":
            require(
                env["GITHUB_WORKFLOW_SHA"] == env["GITHUB_SHA"]
                and env["GITHUB_REF_TYPE"] == "branch",
                "预演工作流来源与分支不符",
            )
            Path("candidate.json").write_text(json.dumps(record), encoding="utf-8")
    output(api=api, updater=updater)


if __name__ == "__main__":
    {"plan": plan, "collect": collect}[sys.argv[1]]()
