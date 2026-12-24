"""Git 通道的文件协议。宿主与 API 共用，API 不接触 Git、部署配置或 Docker。"""

from __future__ import annotations

import json
import os
import tempfile
from contextlib import suppress
from pathlib import Path
from typing import Any

from . import git_repository, protocol

STATE = "git-update.json"
JOBS = "git-jobs.json"
# Bound both status files below the protocol's 16 KiB limit.
HISTORY_LIMIT = 8
JOB_LIMIT = 10
RELEASE_LIMIT = 6
HEARTBEAT = "git-heartbeat.json"
REQUEST = "git-request.json"
REQUEST_FIELDS = {"action", "current", "target", "generation"}
PREPARATION_FIELDS = {"action", "current", "generation", "enabled"}
SOURCE_FIELDS = {"action", "current", "generation", "url", "trusted"}
ACTIVE = frozenset({"checking", "preparing", "building", "switching", "verifying", "reverting"})
STATES = ACTIVE | {
    "idle",
    "available",
    "staged",
    "current",
    "blocked",
    "failed",
    "succeeded",
    "rolled_back",
    "interrupted",
}
REASONS = {
    "git_version": "请在宿主升级 Git 以支持固定仓库解析地址",
    "fetch": "无法读取仓库，请检查网络和只读权限",
    "diverged": "分支历史已分叉，需要人工核对",
    "tag_changed": "发布标签已变化，请重新查询其他发布",
    "changed": "分支已变化，请重新检查更新",
    "incompatible": "依赖、部署或迁移有变化，需要完整部署",
    "build": "前端构建或产物校验失败，保留了当前版本",
    "prepare": "准备源码失败，保留了当前版本",
    "runtime": "未能核对 API、后台服务和网页，请检查部署",
    "busy": "另一个部署任务正在执行，请稍后重试",
    "request": "请求已过期或与当前版本不符，请重新检查",
    "recovered": "切换未通过验证，已恢复切换前的版本",
    "recovery": "未能确认原版本已恢复，请在宿主检查服务",
    "interrupted": "任务中断，请先核对当前运行版本",
}


def _sha(value: Any) -> str | None:
    return value if protocol.is_full_commit(value) else None


def _text(value: Any, limit: int) -> str:
    if not isinstance(value, str):
        return ""
    return "".join(c for c in value if c.isprintable())[:limit]


def supports_settings(state: dict[str, Any]) -> bool:
    # An absent field means an older worker. Null denotes a private host configuration.
    return "source_url" in state and (
        state["source_url"] is None or git_repository.normalize(state["source_url"]) is not None
    )


def valid_settings(body: dict[str, Any]) -> bool:
    if set(body) == PREPARATION_FIELDS:
        return body["action"] == "preparation" and type(body["enabled"]) is bool
    if set(body) != SOURCE_FIELDS or body["action"] != "source":
        return False
    if body["url"] is None:
        return body["trusted"] is False
    url = git_repository.normalize(body["url"])
    return bool(url and url != git_repository.DEFAULT and body["trusted"] is True)


def _when(value: Any) -> str | None:
    return value if isinstance(value, str) and protocol.parse_iso_timestamp(value) else None


def history(state: dict[str, Any]) -> list[dict[str, Any]]:
    """Only include previously active deployments. Never enumerate the cache."""
    result: list[dict[str, Any]] = []
    entries = state.get("history")
    if entries is None:
        entries = [{"commit": state.get("previous")}]
    if not isinstance(entries, list):
        return []
    seen = {state.get("current")} if _sha(state.get("current")) else set()
    for row in entries[:HISTORY_LIMIT]:
        if not isinstance(row, dict) or not (rev := _sha(row.get("commit"))) or rev in seen:
            continue
        seen.add(rev)
        result.append(
            {
                "commit": rev,
                "subject": _text(row.get("subject"), 80),
                "activated_at": _when(row.get("activated_at")),
                "source_url": git_repository.normalize(row.get("source_url")),
            }
        )
    return result


def releases(state: dict[str, Any]) -> list[dict[str, Any]]:
    items = state.get("releases")
    if not isinstance(items, list):
        return []
    seen = {r["commit"] for r in history(state)}
    seen.add(_sha(state.get("current")))
    result = []
    for row in items[:RELEASE_LIMIT]:
        if not isinstance(row, dict) or not (rev := _sha(row.get("commit"))) or rev in seen:
            continue
        tag = _text(row.get("tag"), 40)
        if tag != row.get("tag") or protocol.parse_stable_tag(tag) is None:
            continue
        seen.add(rev)
        result.append({"commit": rev, "tag": tag, "eligible": row.get("eligible") is True})
    return result


def jobs(status: Path) -> list[dict[str, Any]]:
    items = (protocol.read_json_file(status / JOBS) or {}).get("items")
    if not isinstance(items, list):
        return []
    result = []
    for job in items[:JOB_LIMIT]:
        if not isinstance(job, dict):
            continue
        duration = job.get("duration_ms")
        if (
            job.get("action") not in ("check", "apply", "rollback", "stage", "restore")
            or job.get("state")
            not in ("failed", "interrupted", "succeeded", "rolled_back", "available", "staged")
            or not _sha(job.get("current"))
            or not _when(job.get("at"))
            or type(duration) is not int
            or duration < 0
        ):
            continue
        reason = job.get("reason")
        result.append(
            {
                "current": job["current"],
                "target": _sha(job.get("target")),
                "action": job["action"],
                "state": job["state"],
                "at": job["at"],
                "duration_ms": duration,
                "reason": reason if isinstance(reason, str) and reason in REASONS else None,
                "source_url": git_repository.normalize(job.get("source_url")),
            }
        )
    return result


def status_view(
    status: Path, requests: Path, running: str | None, manifest: str | None
) -> dict[str, Any]:
    """只投影公开字段。需要同时核对运行提交、Web 摘要与执行器心跳。"""
    state = protocol.read_json_file(status / STATE) or {}
    pulse = protocol.read_json_file(status / HEARTBEAT) or {}
    age = protocol.seconds_since(pulse.get("at"))
    generation = state.get("generation")
    valid = (
        protocol.is_request_id(generation)
        and isinstance(state.get("state"), str)
        and state["state"] in STATES
        and protocol.is_request_id(pulse.get("instance"))
        and state.get("instance") == pulse["instance"]
    )
    online = bool(valid and age is not None and -5 <= age < 20)
    active = state.get("state") if valid else "offline"
    deployed = _sha(state.get("current"))
    match = bool(
        valid
        and deployed
        and deployed == running
        and manifest
        and manifest == state.get("manifest")
    )
    queued = os.path.lexists(requests / REQUEST)
    busy = active in ACTIVE or queued
    ready = online and match and not busy and active != "interrupted"
    reason = state.get("reason")
    subjects = state.get("subjects")
    summary = [_text(s, 100) for s in subjects[:8]] if isinstance(subjects, list) else []
    target = _sha(state.get("target"))
    catalog = releases(state) if isinstance(state.get("releases"), list) else None
    eligible = {row["commit"] for row in catalog or [] if row["eligible"]}
    local = history(state)
    previous = local[0]["commit"] if local else None
    return {
        "online": online,
        "state": active,
        "busy": busy,
        "queued": queued and active not in ACTIVE,
        "matches": match,
        "generation": generation if valid else None,
        "current": _sha(running),
        "deployed": deployed,
        "target": target,
        "previous": previous,
        "history": local,
        "catalog_supported": valid and "releases" in state,
        "releases": catalog,
        "can_catalog": ready and "releases" in state,
        "can_stage": ready and bool(eligible),
        "can_restore": ready and active == "staged" and target in eligible,
        "jobs": [{**job, "message": REASONS.get(job["reason"])} for job in jobs(status)],
        "branch": _text(state.get("branch"), 100),
        "checked_at": state.get("checked_at")
        if protocol.parse_iso_timestamp(state.get("checked_at"))
        else None,
        "message": REASONS.get(reason) if isinstance(reason, str) else None,
        "subjects": summary,
        "count": state.get("count") if type(state.get("count")) is int else 0,
        "web_changed": state.get("web_changed") is True,
        "auto_prepare": state.get("auto_prepare") is True,
        "prepared": active == "available" and state.get("prepared") is True,
        "action": state.get("action")
        if state.get("action")
        in ("apply", "rollback", "check", "source", "preparation", "catalog", "stage", "restore")
        else None,
        "source_url": git_repository.normalize(state.get("source_url")),
        "source_supported": valid and supports_settings(state),
        "source_changed": state.get("action") == "source" and active == "idle",
        "can_configure": ready and supports_settings(state),
        "can_check": online and match and not busy,
        "can_apply": bool(ready and active == "available" and target and target != running),
        "can_rollback": bool(ready and previous and previous != running),
    }


def matches(body: dict[str, Any], state: dict[str, Any]) -> bool:
    """检查、安装、回退都绑定界面取到的那一代状态。"""
    settings = valid_settings(body)
    if not settings and set(body) != REQUEST_FIELDS:
        return False
    if not protocol.is_request_id(body["generation"]) or body["generation"] != state.get(
        "generation"
    ):
        return False
    if not _sha(body["current"]) or body["current"] != state.get("current"):
        return False
    if settings:
        if (
            not supports_settings(state)
            or state.get("source_supported", True) is not True
            or state.get("state") in ACTIVE | {"interrupted"}
        ):
            return False
        if body["action"] == "preparation":
            return (
                type(state.get("auto_prepare")) is bool and body["enabled"] != state["auto_prepare"]
            )
        url = git_repository.normalize(body["url"]) or git_repository.DEFAULT
        return bool(url != state.get("source_url"))
    if body["action"] == "catalog":
        return (
            "releases" in state
            and state.get("catalog_supported", True) is True
            and body["target"] is None
            and state.get("state") not in ACTIVE | {"interrupted"}
        )
    if body["action"] == "check":
        return body["target"] is None
    if (
        state.get("state") == "interrupted"
        or not _sha(body["target"])
        or body["target"] == body["current"]
    ):
        return False
    if body["action"] in ("stage", "restore"):
        if state.get("state") in ACTIVE or not any(
            row["commit"] == body["target"] and row["eligible"] for row in releases(state)
        ):
            return False
        return body["action"] == "stage" or (
            state.get("state") == "staged" and body["target"] == state.get("target")
        )
    if body["action"] == "apply":
        return state.get("state") == "available" and body["target"] == state.get("target")
    return body["action"] == "rollback" and any(
        row["commit"] == body["target"] for row in history(state)
    )


def submit(directory: Path, body: dict[str, Any]) -> None:
    """用同目录硬链接原子占位，绝不覆盖正在执行或尚未领取的请求。"""
    if not protocol.directory_ready(directory):
        raise OSError("missing queue")
    fd, name = tempfile.mkstemp(dir=directory, prefix=".git-request-")
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as stream:
            os.fchmod(fd, 0o640)
            json.dump({**body, "created_at": protocol.iso_now()}, stream)
            stream.flush()
            os.fsync(fd)
        os.link(name, directory / REQUEST)
    finally:
        with suppress(FileNotFoundError):
            os.unlink(name)
