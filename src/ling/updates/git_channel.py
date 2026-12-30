"""Git 通道的文件协议。宿主与 API 共用，API 不接触 Git、部署配置或 Docker。"""

from __future__ import annotations

import json
import os
import re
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
MAINTENANCE = frozenset({"stopping", "backing_up", "drilling", "migrating", "starting"})
ACTIVE = MAINTENANCE | {"checking", "preparing", "building", "switching", "verifying", "reverting"}
DAILY = "0172_daily_planning"
GRAPH_PROTOCOL = 1
EFFECTS = {
    "drafts": "部分来自旧消息、尚未发送的联系草稿和推断会重置。已发送和待查回执的内容会保留。",
    "reminders": "有效约定会生成定时提醒，已到期的约定可能在恢复收发后触发。",
    "clients": "网页会随服务更新，完成后请刷新已打开的标签页。独立客户端需支持目标接口。",
    "configuration": "沿用当前端口和配置，新版部署模板不会覆盖已有设置。",
    "proxy": "使用反向代理时，请核对语音通话和设备连接所需的 WebSocket 路径。",
}
STATES = ACTIVE | {
    "idle",
    "available",
    # Old clients must never offer a code-only install for a schema change.
    "upgrade_ready",
    "maintenance",
    "staged",
    "current",
    "blocked",
    "failed",
    "succeeded",
    "rolled_back",
    "interrupted",
}
REASONS = {
    "plan_required": "当前网页无法展示完整影响，请管理员在维护工具核对并确认本次升级计划",
    "schema_incomplete": "历史日程表缺少 anchor_source_key，请先核对 0179 的字段和唯一约束",
    "checks_failed": "未能确认这个提交通过升级检查，请查看失败项，当前版本继续运行",
    "checks_pending": "升级检查仍在运行，完成后请重新检查",
    "checks_required": "缺少这个提交的升级验证，请重新检查或由管理员核准",
    "git_version": "请在宿主升级 Git 以支持固定仓库解析地址",
    "fetch": "无法读取仓库，请检查网络和只读权限",
    "diverged": "分支历史已分叉，需要人工核对",
    "local_ahead": "本机版本领先于所选分支，已包含该分支的全部提交。",
    "tag_changed": "发布标签已变化，请重新查询其他发布",
    "changed": "已选提交或升级条件有变化，请重新检查更新",
    "incompatible": "依赖、部署或迁移有变化，需要完整部署",
    "version": "版本信息不一致，请核对应用、安装包和网页版本",
    "dependencies": "运行依赖或版本信息有变化，请先准备匹配的运行镜像",
    "runtime_reference": "请在 runtime_images 中填写仓库名@sha256:摘要或完整本机镜像 ID，自动构建请移除此条配置。",
    "runtime_missing": "未能读取指定的本机运行镜像，请在部署主机导入该镜像或核对完整镜像 ID。",
    "web_dependencies": "网页构建依赖有变化，请先更新宿主构建镜像",
    "contract": "接口契约有变化，尚未确认现有客户端兼容",
    "deployment": "部署配置有变化，请先核对宿主部署",
    "tool_restored": "新更新服务未通过启动核对，已恢复原更新服务。应用未切换。",
    "host_tool": "目标包含宿主工具变更，请先接入匹配的更新服务",
    "schema": "数据库迁移不在当前更新器已验证的范围内，服务未切换",
    "bridge": "这次要升级日程数据，请管理员先接入支持备份和迁移的启动器",
    "bridge_target": "分支或来源已变化，请管理员重新核对过渡版本的升级目标",
    "database": "数据库版本或表结构与升级条件不符，请核对部署",
    "backup_dir": "未配置可用的私有备份目录，请管理员检查目录和剩余空间",
    "backup": "备份或恢复验证未完成，数据库未升级，已核验原服务",
    "stopped": "未能安全暂停收发，已核验原服务",
    "migration_failed": "数据库未升级，已核验原服务",
    "schema_recovered": "已恢复旧程序并保留日程新字段，可重新检查并继续升级",
    "maintenance": "暂时无法核实升级结果。已保留现场，请管理员核对后继续",
    "unsafe_rollback": "旧程序可能覆盖新的日程安排，不能直接回退",
    "build": "前端构建或产物校验失败，保留了当前版本",
    "prepare": "准备源码失败，保留了当前版本",
    "runtime": "未能核对 API、后台服务和网页，请检查部署",
    "busy": "另一个部署任务正在执行，请稍后重试",
    "request": "请求已过期或与当前版本不符，请重新检查",
    "recovered": "切换未通过验证，已恢复切换前的版本",
    "recovery": "未能确认原版本已恢复，请在宿主检查服务",
    "interrupted": "任务中断，请先核对当前运行版本",
}


def _head(value: Any) -> str | None:
    if (
        isinstance(value, str)
        and re.fullmatch(r"[0-9]{4}_[a-z0-9_]{1,27}", value)
        and (value in ("0171_relationship_settings", DAILY) or int(value[:4]) > 172)
    ):
        return value
    return None


def _upgrade(state: dict[str, Any]) -> bool:
    dest = _head(state.get("migration"))
    if dest == DAILY:
        return True
    start = _head(state.get("schema"))
    count = state.get("migration_count")
    steps = state.get("migration_steps")
    if steps is not None:
        return bool(
            start
            and dest
            and dest > start
            and steps
            and isinstance(steps, list)
            and type(count) is int
            and len(steps) == count
            and steps[-1] == dest
            and start not in steps
            and all(_head(s) for s in steps)
            and len(set(steps)) == count
        )
    return bool(
        start
        and dest
        and dest > start
        and type(count) is int
        and 0 < count <= int(dest[:4]) - int(start[:4])
    )


def _messages(value: Any, messages: dict[str, str]) -> list[str]:
    if not isinstance(value, list):
        return []
    return [
        messages[k] for k in dict.fromkeys(k for k in value if isinstance(k, str) and k in messages)
    ]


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


def version_field(value: Any) -> dict[str, str]:
    if (
        isinstance(value, str)
        and len(value) <= 32
        and re.fullmatch(r"[0-9]+\.[0-9]+\.[0-9]+", value)
    ):
        return {"version": value}
    return {}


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
                **version_field(row.get("version")),
                "subject": _text(row.get("subject"), 80),
                "activated_at": _when(row.get("activated_at")),
                "source_url": git_repository.normalize(row.get("source_url")),
                **({"rollback_blocked": True} if row.get("rollback_blocked") is True else {}),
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
        result.append(
            {
                "commit": rev,
                "tag": tag,
                "eligible": row.get("eligible") is True,
                **({"forward": True} if row.get("forward") is True else {}),
            }
        )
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
            job.get("action") not in ("check", "apply", "upgrade", "rollback", "stage", "restore")
            or job.get("state")
            not in (
                "failed",
                "interrupted",
                "succeeded",
                "rolled_back",
                "available",
                "upgrade_ready",
                "maintenance",
                "staged",
            )
            or not _sha(job.get("current"))
            or not _when(job.get("at"))
            or type(duration) is not int
            or duration < 0
        ):
            continue
        reason = job.get("reason")
        times = job.get("timings_ms")
        if not isinstance(times, dict):
            times = {}
        result.append(
            {
                "task_id": job["task_id"] if protocol.is_request_id(job.get("task_id")) else None,
                "current": job["current"],
                "target": _sha(job.get("target")),
                "action": job["action"],
                "state": job["state"],
                "at": job["at"],
                "duration_ms": duration,
                "timings_ms": {
                    key: value
                    for key, value in times.items()
                    if key in ACTIVE and type(value) is int and 0 <= value <= duration
                },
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
    ready = online and match and not busy and active not in ("interrupted", "maintenance")
    reason = state.get("reason")
    subjects = state.get("subjects")
    summary = [_text(s, 100) for s in subjects[:8]] if isinstance(subjects, list) else []
    target = _sha(state.get("target"))
    catalog = releases(state) if isinstance(state.get("releases"), list) else None
    eligible = {row["commit"] for row in catalog or [] if row["eligible"]}
    local = history(state)
    bridge = bool(state.get("bridge"))
    previous = local[0]["commit"] if local else None
    return {
        "online": online,
        "instance": state.get("instance") if valid else None,
        "task_id": state.get("task_id") if protocol.is_request_id(state.get("task_id")) else None,
        "release_summary": _text(state.get("release_summary"), 180) or None,
        "state": active,
        "busy": busy,
        "queued": queued and active not in ACTIVE,
        "matches": match,
        "generation": generation if valid else None,
        "current": _sha(running),
        "deployed": deployed,
        "target": target,
        "newer_available": state.get("newer_available") is True,
        "release_tag": state.get("release_tag")
        if protocol.parse_stable_tag(state.get("release_tag"))
        else None,
        "plan_id": state.get("plan_id") if protocol.is_request_id(state.get("plan_id")) else None,
        "previous": previous,
        "history": local,
        "catalog_supported": valid and not bridge and "releases" in state,
        "releases": catalog,
        "can_tools": bool(
            ready
            and active == "blocked"
            and not bridge
            and state.get("tools_ready") is True
            and target
            and target != running
        ),
        "can_catalog": ready and not bridge and "releases" in state,
        "can_stage": ready and not bridge and bool(eligible),
        "can_restore": ready and not bridge and active == "staged" and target in eligible,
        "jobs": [{**job, "message": REASONS.get(job["reason"])} for job in jobs(status)],
        "branch": _text(state.get("branch"), 100),
        "checked_at": state.get("checked_at")
        if protocol.parse_iso_timestamp(state.get("checked_at"))
        else None,
        "message": REASONS.get(reason) if isinstance(reason, str) else None,
        "effects": _messages(state.get("effects"), EFFECTS),
        "blockers": _messages(state.get("blockers"), REASONS),
        "migration_steps": state.get("migration_steps") if _upgrade(state) else None,
        "subjects": summary,
        "count": state.get("count") if type(state.get("count")) is int else 0,
        "checks": state.get("checks")
        if state.get("checks") in (
            "passed", "failed", "pending", "unknown", "local", "regression_failed", "regression_pending"
        )
        else None,
        "web_changed": state.get("web_changed") is True,
        "unchanged": active == "current" and state.get("unchanged") is True,
        "cache_hit": state.get("cache_hit") is True,
        "runtime_changed": state.get("runtime_changed") is True,
        "builder_changed": state.get("builder_changed") is True,
        "target_version": _text(state.get("target_version"), 32) or None,
        "auto_prepare": state.get("auto_prepare") is True,
        "prepared": active in ("available", "upgrade_ready") and state.get("prepared") is True,
        "migration": _head(state.get("migration")) if _upgrade(state) else None,
        "migration_count": state.get("migration_count", 0) if _upgrade(state) else 0,
        "schema": _head(state.get("schema")),
        "bridge": bridge,
        "action": state.get("action")
        if state.get("action")
        in (
            "apply",
            "upgrade",
            "rollback",
            "check",
            "source",
            "preparation",
            "tools",
            "catalog",
            "stage",
            "restore",
        )
        else None,
        "source_url": git_repository.normalize(state.get("source_url")),
        "source_supported": valid and not bridge and supports_settings(state),
        "source_changed": state.get("action") == "source" and active == "idle",
        "can_configure": ready and not bridge and supports_settings(state),
        "can_check": online and match and not busy and active != "maintenance",
        "can_apply": bool(
            ready
            and active == "available"
            and state.get("migration") is None
            and target
            and target != running
        ),
        "can_upgrade": bool(
            ready and active == "upgrade_ready" and _upgrade(state) and target and target != running
        ),
        "can_rollback": ready
        and not bridge
        and any(not row.get("rollback_blocked") for row in local),
    }


def matches(body: dict[str, Any], state: dict[str, Any]) -> bool:
    """检查、安装、回退都绑定界面取到的那一代状态。"""
    if state.get("state") in ACTIVE | {"maintenance"}:
        return False
    if state.get("bridge") and body.get("action") not in ("check", "upgrade"):
        return False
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
    if body["action"] == "tools":
        return (
            state.get("state") == "blocked"
            and body["target"] == state.get("target")
            and (state.get("can_tools") is True or state.get("tools_ready") is True)
        )
    if body["action"] in ("stage", "restore"):
        if state.get("state") in ACTIVE or not any(
            row["commit"] == body["target"] and row["eligible"] for row in releases(state)
        ):
            return False
        return body["action"] == "stage" or (
            state.get("state") == "staged" and body["target"] == state.get("target")
        )
    if body["action"] == "apply":
        return (
            state.get("state") == "available"
            and state.get("migration") is None
            and body["target"] == state.get("target")
        )
    if body["action"] == "upgrade":
        return (
            state.get("state") == "upgrade_ready"
            and _upgrade(state)
            and body["target"] == state.get("target")
        )
    return body["action"] == "rollback" and any(
        row["commit"] == body["target"] and not row.get("rollback_blocked")
        for row in history(state)
    )


def existing_task(requests: Path, body: dict[str, Any], view: dict[str, Any]) -> str | None:
    """A generation can enqueue only one install. Reconnects may look it up, never replay it."""
    if (
        set(body) != REQUEST_FIELDS
        or body["action"] not in ("apply", "upgrade", "rollback", "restore")
        or not protocol.is_request_id(body["generation"])
        or not _sha(body["current"])
        or not _sha(body["target"])
    ):
        return None
    for item in [view, *view.get("jobs", [])]:
        if item.get("task_id") == body["generation"] and all(
            item.get(key) == body[key] for key in ("action", "current", "target")
        ):
            return item["state"]
    queued = protocol.read_json_file(requests / REQUEST)
    if queued and all(queued.get(k) == v for k, v in body.items()):
        return "queued"
    return None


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
