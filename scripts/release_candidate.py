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


# Reusable jobs and push jobs run the same checked-in workflow at the same SHA.
# A changed lock, workflow, matrix or checkout cannot carry over evidence.
MAIN = {
    "ci": {name.removeprefix("ci / ") for name in REQUIRED if name.startswith("ci / ")},
    "mobile": {"analyze"},
}


SHARD_STEPS = {
    "1": [
        "安装",
        "核对 PostgreSQL 备份与恢复客户端",
        "补建 `ling` 数据库（安装器/更新器的就绪探针固定连它）",
        "校验可信发布目录（catalog.py validate）",
        "更新器与控制权限",
        "静态检查",
        "仪表盘首屏延迟验收",
        "对话记忆与主动投递时序验收",
        "安装浏览器依赖",
        "桌面与通话浏览器验收",
        "测试",
    ],
    "2": [
        "安装",
        "核对 PostgreSQL 备份与恢复客户端",
        "补建 `ling` 数据库（安装器/更新器的就绪探针固定连它）",
        "迁移链 + alembic check",
        "数据库升级路径",
        "登录与事件循环测试",
        "媒体排队延迟测试",
        "入站诊断与记忆召回时序验收",
        "实时通话时序验收",
        "测试",
    ],
    "3": [
        "安装",
        "核对 PostgreSQL 备份与恢复客户端",
        "补建 `ling` 数据库（安装器/更新器的就绪探针固定连它）",
        "备份恢复与投递保护",
        "多实例真实投递与来源验收",
        "群约定、桌面交付、消息接收与工具续写时序验收",
        "日程生成与时间轴验收",
        "事项重启验收",
        "测试",
    ],
}


def main_gate(kind: str, sha: str, before: int) -> str:
    path = f".github/workflows/{kind}.yml"
    page = json.loads(github(f"actions/runs?head_sha={sha}&per_page=100"))
    runs = page["workflow_runs"]
    require(page["total_count"] == len(runs), "主线运行记录不完整")
    found = [
        r for r in runs if r["path"] == path and r["event"] == "push" and r["head_branch"] == "main"
    ]
    require(len(found) == 1, "缺少唯一的同提交主线检查")
    job_run = found[0]
    run = job_run["id"]
    require(
        type(run) is int
        and 0 < run < before
        and job_run["head_sha"] == sha
        and job_run["repository"]["full_name"] == job_run["head_repository"]["full_name"] == REPO
        and job_run["status"] == "completed"
        and job_run["conclusion"] == "success"
        and job_run["run_attempt"] == 1
        and timedelta(0)
        <= datetime.now(UTC) - datetime.fromisoformat(job_run["created_at"])
        < timedelta(days=1),
        "主线检查来源、结果或时间不符",
    )
    page = json.loads(github(f"actions/runs/{run}/attempts/1/jobs?per_page=100"))
    jobs = page["jobs"]
    require(
        page["total_count"] == len(jobs) == len(MAIN[kind])
        and {j["name"] for j in jobs} == MAIN[kind],
        "主线任务不完整",
    )
    for j in jobs:
        tests = j["name"].startswith("test (")
        needed = (
            set(SHARD_STEPS[j["name"][-2]])
            if tests
            else ({"Run pnpm test", "Run pnpm build"} if kind == "ci" else {"静态分析", "单元测试"})
        )
        passed = {
            step["name"]
            for step in j["steps"]
            if step["conclusion"] == "success" and step["status"] == "completed"
        }
        require(
            j["run_id"] == run
            and j["run_attempt"] == 1
            and j["head_sha"] == sha
            and j["status"] == "completed"
            and j["conclusion"] == "success"
            and j["labels"] == ["ubuntu-24.04" if tests else "ubuntu-latest"]
            and needed <= passed,
            "主线任务环境或步骤不符",
        )
    return str(run)


def recheck(gates: dict, sha: str, before: int) -> None:
    require(isinstance(gates, dict) and gates.keys() <= MAIN.keys(), "未知的复用项目")
    for kind, value in gates.items():
        require(value == main_gate(kind, sha, before), "主线检查已变化")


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
    if record.get("gates"):
        recheck(record["gates"], sha, run)
        expected.update(schema=2, gates=record["gates"])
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
    proof = read_receipt(run, sha, version)
    gates = proof.get("gates", {})
    expected = {name for name in REQUIRED if name.split(" / ")[0] not in gates}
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
        sorted(passed) == sorted(expected)
        and len(jobs) == len(expected) + 2 + len(gates)
        and {j["name"] for j in jobs if j["conclusion"] == "skipped"}
        == {"promote", "release", *gates},
        "预演任务有遗漏、跳过或重复",
    )
    return proof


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
    gates = {}
    if (
        env["GITHUB_REPOSITORY"] == REPO
        and env["GITHUB_RUN_ATTEMPT"] == "1"
        and env["GITHUB_WORKFLOW_SHA"] == env["GITHUB_SHA"]
        and env["GITHUB_EVENT_NAME"] in ("push", "workflow_dispatch")
    ):
        for name in MAIN:
            try:
                gates[name] = main_gate(name, env["GITHUB_SHA"], int(env["GITHUB_RUN_ID"]))
            except (
                OSError,
                subprocess.SubprocessError,
                ValueError,
                KeyError,
                TypeError,
                AttributeError,
            ) as exc:
                print(f"{name} 需重新运行 ({type(exc).__name__})")
            else:
                print(f"复用同一提交的 {name} 检查 {gates[name]}")
    output(mode="build", **gates)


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
        require(
            env["GITHUB_REPOSITORY"] == REPO
            and env["GITHUB_RUN_ATTEMPT"] == "1"
            and env["GITHUB_WORKFLOW_SHA"] == env["GITHUB_SHA"],
            "预演来源变化",
        )
        refreshed = find_candidate(env["GITHUB_SHA"], info["version"], int(env["GITHUB_RUN_ID"]))
        require(
            (str(refreshed["run"]), refreshed["api"], refreshed["updater"])
            == (info["source"], api, updater),
            "预演凭据已变化",
        )
        print(f"已验证的候选来自运行 {info['source']}")
    else:
        gates = {k: info[k] for k in MAIN if info.get(k)}
        expected = ["skipped" if k in gates else "success" for k in MAIN]
        require(
            info["mode"] == "build" and results == [*expected, "success", "success"],
            "构建或测试未全部通过",
        )
        if gates:
            require(
                env["GITHUB_REPOSITORY"] == REPO
                and env["GITHUB_RUN_ATTEMPT"] == "1"
                and env["GITHUB_WORKFLOW_SHA"] == env["GITHUB_SHA"],
                "无法确认主线检查来源",
            )
            recheck(gates, env["GITHUB_SHA"], int(env["GITHUB_RUN_ID"]))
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
            if gates:
                record.update(schema=2, gates=gates)
            Path("candidate.json").write_text(json.dumps(record), encoding="utf-8")
    output(api=api, updater=updater)


if __name__ == "__main__":
    {"plan": plan, "collect": collect}[sys.argv[1]]()
