"""Host-only Git update worker. Run as a separate service, never in the API process."""

from __future__ import annotations

import argparse
import hashlib
import json
import logging
import os
import signal
import subprocess
import threading
import time
import tomllib
from pathlib import Path
from typing import Any

from ling.updates import git_channel as channel
from ling.updates import git_repository, protocol

from . import (
    git_backup,
    git_chain,
    git_checks,
    git_environment,
    git_plan,
    git_schema,
    git_supervisor,
)
from .git_progress import progress
from .git_runtime import ComposeRuntime
from .git_source import INPUTS, GitSource, Refused, manifest
from .git_transition import Transition

LOG = logging.getLogger(__name__)
CHECK_INTERVAL = 300


class Executor:
    def __init__(self, config: dict[str, Any], source: GitSource, runtime: ComposeRuntime):
        self.source = source
        self.runtime = runtime
        self.runtime.chain = []
        self.runtime.shapes = {}
        self.accepted = ""
        self.offer = source.root / "checked-plan.json"
        self.plan_id: str | None = None
        self.config = config
        self.status = Path(config["status"])
        self.request = Path(config["requests"]) / channel.REQUEST
        self.lock = Path(config["install_lock"])
        self.instance = protocol.new_request_id()
        self.record = source.root / "deployment.json"
        self.consent = source.root / "upgrade-consent.json"
        self.settings_file = source.root / "git-settings.json"
        # Never project a host-configured SSH URL, path or private clone credential.
        self.url = git_repository.DEFAULT if source.remote == git_repository.DEFAULT else None
        self.auto_prepare = False
        self.next_check = time.monotonic() + CHECK_INTERVAL
        self.view: dict[str, Any] = {}
        self.guard: dict[str, Any] = {}
        self.transition = Transition(self)
        self.tool_tree = ""
        self.handoff = False
        self.failure = "runtime"
        self.phase_start: float | None = None
        self.timings: dict[str, float] = {}

    def emit(self, state: str, **fields: Any) -> None:
        if self.phase_start is not None:
            now = time.monotonic()
            previous = self.view.get("state")
            if previous in channel.ACTIVE:
                self.timings[previous] = self.timings.get(previous, 0) + now - self.phase_start
            self.phase_start = now if state in channel.ACTIVE else None
        self.view.setdefault("releases", None)
        self.view.update(
            fields,
            instance=self.instance,
            state=state,
            branch=self.source.branch,
            source_url=self.url,
            auto_prepare=self.auto_prepare,
            bridge=bool(self.guard.get("bridge")),
            schema=self.guard.get("schema"),
            generation=protocol.new_request_id(),
        )
        protocol.atomic_write_json(self.status / channel.STATE, self.view)

    def heartbeat(self) -> None:
        protocol.atomic_write_json(
            self.status / channel.HEARTBEAT, {"at": protocol.iso_now(), "instance": self.instance}
        )

    def _scope(self) -> str:
        return hashlib.sha256((self.source.remote + "\0" + self.source.branch).encode()).hexdigest()

    def _settings(self) -> None:
        if not os.path.lexists(self.settings_file):
            return
        saved = protocol.read_json_file(self.settings_file)
        if not saved or "url" not in saved:
            raise Refused("request")
        if saved["url"] is not None:
            url = git_repository.normalize(saved["url"])
            if url is None:
                raise Refused("request")
            self.source.select(url)
            self.url = url
        self.auto_prepare = saved.get("enabled") is True and saved.get("scope") == self._scope()

    def start(self, *, preserve_queued: bool = False) -> None:
        record = protocol.read_json_file(self.record)
        if not record or not protocol.is_full_commit(record.get("current")):
            raise Refused("runtime")
        old = protocol.read_json_file(self.status / channel.STATE) or {}
        pending = os.path.lexists(self.request)
        interrupted = old.get("state") in channel.ACTIVE or pending
        # Do not advertise the prior owner's view while startup is rechecking
        # the installation. Remove stale requests before publishing a new view.
        protocol.remove_file(self.status / channel.HEARTBEAT)
        self._settings()
        self.runtime.managed = True
        self.guard = record.pop("guard", {})
        if self.guard.get("shape"):
            self.runtime.shapes[self.guard["schema"]] = self.guard["shape"]
        self.runtime.guarded = bool(self.guard)
        self.view = record
        if os.path.lexists(self.transition.path):
            if not self.guard:
                self.runtime.shapes = dict(self.config.get("approved_shapes", {}))
            if pending:
                protocol.remove_file(self.request)
            with protocol.FileLock(self.lock, blocking=False):
                self._recover()
            self.heartbeat()
            return
        if (
            preserve_queued
            and old.get("state") not in channel.ACTIVE
            and old.get("current") == record["current"]
            and old.get("branch") == self.source.branch
            and old.get("source_url") == self.url
            and pending
        ):
            # Only a queued request can retain its original generation. The
            # private plan digest is compared to a fresh decision at execution.
            self.view = {**old, **record, "instance": self.instance}
            offer = protocol.read_json_file(self.offer) or {}
            if offer.get("plan_id") and offer["plan_id"] == old.get("plan_id"):
                self.plan_id = offer["plan_id"]
                self.accepted = offer["decision"]
            request = protocol.read_json_file(self.request) or {}
            if request.get("generation") == old.get("task_id") and old.get("task_id"):
                protocol.remove_file(self.request)  # Already executed. Keep the receipt.
            protocol.atomic_write_json(self.status / channel.STATE, self.view)
            self.heartbeat()
            return
        if pending:
            protocol.remove_file(self.request)
        try:
            self.runtime.verify(record["current"])
        except Exception:
            self.emit("interrupted", reason="runtime")
        else:
            self.emit(
                "interrupted" if interrupted else "idle",
                reason="interrupted" if interrupted else None,
            )
        self.heartbeat()

    def _recover(self) -> None:
        job = protocol.read_json_file(self.transition.path) or {}
        self.view.update(
            task_id=job.get("task"), action=job.get("action"), target=job.get("target")
        )
        before = {**self.view, "current": job.get("old", self.view["current"])}
        started = time.monotonic()
        try:
            reason = self.transition.reconcile()
        except Exception as exc:
            LOG.warning("transition needs operator review (%s)", type(exc).__name__)
            self.emit("maintenance", reason="maintenance")
        else:
            back = self.view.get("action") in ("restore", "rollback")
            self.emit("failed" if reason else "rolled_back" if back else "succeeded", reason=reason)
        self._log_result(before, started)

    def attach(self, current: str) -> None:
        """Add the startup gate to an existing Git snapshot without migrating or changing code."""
        with protocol.FileLock(self.lock, blocking=False):
            record = protocol.read_json_file(self.record) or {}
            if (
                not protocol.is_full_commit(current)
                or record.get("current") != current
                or record.get("guard")
                or os.path.lexists(self.request)
                or os.path.lexists(self.transition.path)
            ):
                raise Refused("bridge")
            self._settings()
            self.runtime.managed = True
            self.runtime.verify(current)
            self.runtime.preflight(current)
            self.runtime.shapes = dict(self.config.get("approved_shapes", {}))
            cluster, revision = git_backup.database(self.runtime)
            if revision != git_schema.BEFORE and not git_schema.valid_head(revision):
                raise Refused("database")
            git_backup.RecoveryPoint(self.runtime, current)
            self.view = {**record, "action": "attach", "target": current}
            self.guard = {"cluster": cluster, "schema": revision}
            self.runtime.guarded = True
            self.runtime.preflight(current, attaching=True)
            self.transition.execute(current, current, protocol.new_request_id())
            self.emit("idle", target=None, reason=None)

    def bridge(self, target: str) -> None:
        """Attach a pinned, 0171-compatible bridge to an existing Git deployment."""
        with protocol.FileLock(self.lock, blocking=False):
            record = protocol.read_json_file(self.record)
            if (
                not record
                or record.get("current") != git_plan.BASE
                or record.get("guard")
                or not protocol.is_full_commit(target)
                or os.path.lexists(self.transition.path)
                or os.path.lexists(self.request)
            ):
                raise Refused("bridge")
            self._settings()
            self.view = record
            self.runtime.managed = True
            old = record["current"]
            self.runtime.verify(old)
            self.runtime.preflight(old)
            if git_backup.database(self.runtime)[1] != git_schema.BEFORE:
                raise Refused("database")
            git_backup.RecoveryPoint(self.runtime, old)
            self._pin(target, fetch=True)
            rev = git_plan.make_bridge(self.source, target)
            self.source.prepare(rev, None)
            self.runtime.verify(old)
            self._pin(target)
            self.runtime.guarded = True
            self.runtime.preflight(rev, attaching=True)
            self.view.update(action="bridge", target=rev, subjects=["日程升级过渡版"])
            self.transition.execute(old, rev, protocol.new_request_id(), successor=target)
            self.emit("idle", target=None, subjects=[], reason=None)

    def maintain(self, target: str, *, resume: bool) -> None:
        """Operator-only recovery. Neither operation accepts a target from a Web request."""
        with protocol.FileLock(self.lock, blocking=False):
            record = protocol.read_json_file(self.record) or {}
            self.guard = record.pop("guard", {})
            if self.guard.get("shape"):
                self.runtime.shapes[self.guard["schema"]] = self.guard["shape"]
            self._settings()
            if not self.guard.get("bridge") and self.guard.get("cluster"):
                self.view = record
                pending = protocol.read_json_file(self.transition.path) or {}
                self.view.update(
                    task_id=pending.get("task"), action=pending.get("action"), target=target
                )
                self.runtime.managed = self.runtime.guarded = True
                if resume:
                    self.transition.resume(target)
                else:
                    self.transition.repair(target)
                protocol.remove_file(self.consent)
                self.emit("succeeded", reason=None)
                return
            if (
                not protocol.is_full_commit(target)
                or not self.guard.get("bridge")
                or record.get("current") != self.guard["bridge"]
                or self.guard["scope"] != self._scope()
                or os.path.lexists(self.request)
            ):
                raise Refused("bridge_target")
            self.view = record
            self.runtime.managed = self.runtime.guarded = True
            if resume:
                self.transition.resume(target)
                self.emit("succeeded", reason=None)
                return
            if os.path.lexists(self.transition.path):
                raise Refused("maintenance")
            current = record["current"]
            self.runtime.verify(current)
            self._pin(target, fetch=True)
            git_plan.validate_bridge_target(self.source, target)
            if (
                any(
                    (self.source.path(current) / path).read_bytes()
                    != (git_plan.ROOT / path).read_bytes()
                    for path in git_plan.PATCH
                )
                or git_backup.database(self.runtime, self.guard["cluster"])[1]
                != self.guard["schema"]
            ):
                raise Refused("bridge_target")
            self._pin(target)
            self.guard["successor"] = target
            protocol.atomic_write_json(self.record, {**record, "guard": self.guard}, mode=0o600)
            self.emit("idle", target=None, subjects=[], reason=None)

    def _version(self, rev: str) -> dict[str, str]:
        try:
            file = self.runtime.path(rev) / "pyproject.toml"
            value = tomllib.loads(file.read_text(encoding="utf-8"))["project"]["version"]
        except (KeyError, OSError, TypeError, ValueError):
            return {}
        return channel.version_field(value)

    def _record(self, current: str, previous: str | None) -> None:
        history = channel.history(self.view)
        if self.view.get("action") == "rollback":
            entry = next(row for row in history if row["commit"] == current)
        else:
            subjects = self.view.get("subjects") or [""]
            entry = {"commit": current, "subject": subjects[0][:80], "source_url": self.url}
        older = []
        if previous:
            older = [
                {**self.view.get("active_entry", {"commit": previous}), **self._version(previous)}
            ]
            older.extend(row for row in history if row["commit"] not in (current, previous))
        if self.view.get("action") == "upgrade":
            older = [{**row, "rollback_blocked": True} for row in older]
        data = {
            "active_entry": {**entry, **self._version(current), "activated_at": protocol.iso_now()},
            "history": older[: channel.HISTORY_LIMIT],
            "current": current,
            "previous": previous,
            "manifest": manifest(self.runtime.path(current)),
        }
        private = {**data, "guard": self.guard} if self.guard else data
        protocol.atomic_write_json(self.record, private, mode=0o600)
        if self.config.get("managed_layout"):
            self.runtime.publish(current, self.guard, data["active_entry"].get("version", ""))
        self.view.update(data)

    def _plan(
        self, current: str, target: str, *, operator: bool = False
    ) -> tuple[dict[str, Any], str]:
        info, kind = self._impact(current, target)
        if info.get("runtime_changed"):
            try:
                git_environment.runtime_reference(self.config, target)
            except Refused as exc:
                info.setdefault("blockers", []).append(exc.code)
                if kind in ("fast", "chain"):
                    kind = exc.code
        if version := info.get("target_version"):
            try:
                notes = json.loads(self.source.blob(target, "deploy/update-notes.json"))
                summary = notes["notes"][version]["summary"]
                if notes["schema"] == 1 and isinstance(summary, str):
                    info["release_summary"] = summary[:180]
            except (
                Refused,
                OSError,
                subprocess.SubprocessError,
                KeyError,
                TypeError,
                ValueError,
                RecursionError,
            ):
                pass  # Release notes are optional and never authorize a switch.
        if self._needs_checks(current, target) and kind != "unchanged":
            status, refusal = self._check_result(current, target, info["web_changed"])
            info["checks"] = status
            if refusal:
                info["blockers"] = list(dict.fromkeys([*info.get("blockers", []), refusal]))
                if kind in ("fast", "chain"):
                    return info, refusal
        if kind == "chain" and self.runtime.graph and not operator:
            reader = self.runtime.path(current) / "src/ling/updates/git_channel.py"
            if not reader.is_file() or b"GRAPH_PROTOCOL = 1" not in reader.read_bytes():
                # Older readers check the count against the numeric difference.
                # Never shorten a branched path to fit an old page.
                start = self.guard["schema"]
                fits = git_schema.valid_head(start) and info["migration_count"] <= (
                    int(info["migration"][:4]) - int(start[:4])
                )
                if not fits or self._approval(current).get("token") != self._token(kind, info):
                    info["blockers"] = ["plan_required"]
                    return info, "plan_required"
        return info, kind

    def _approval(self, current: str) -> dict[str, Any]:
        receipt = protocol.read_json_file(self.consent) or {}
        if receipt.get("current") == current and receipt.get("scope") == self._scope():
            return receipt
        return {}

    def clear_plan(self) -> None:
        """Cancel a pinned target without changing any running program or database."""
        with protocol.FileLock(self.lock, blocking=False):
            if os.path.lexists(self.request) or os.path.lexists(self.transition.path):
                raise Refused("busy")
            protocol.remove_file(self.consent)

    def find_repair(self) -> None:
        """Inspect the configured branch while the stopped application is unavailable."""
        self._settings()
        job = protocol.read_json_file(self.transition.path) or {}
        if job.get("phase") != "held" or job.get("scope") != self._scope():
            raise Refused("maintenance")
        print("原任务", job["task"], "已暂停，当前目标", job["target"])
        print("同源分支", self.source.branch, self.source.branch_tip())
        for tag, commit in self.source.stable_tags().items():
            print(tag, commit)
        command = "ling resume " + job["task"] + " " if self.config.get("managed_layout") else ""
        print(f"仅查询远端。使用 {command}--retarget 完整提交号 时将核实数据兼容性。")

    def _token(self, kind: str, info: dict[str, Any]) -> str:
        data = json.dumps(self._decision(kind, info), sort_keys=True).encode()
        return hashlib.sha256(data).hexdigest()

    def review(self, target: str, tag: str | None, confirm: str | None, execute: bool) -> None:
        """Operator fallback for readers that cannot show the complete upgrade impact."""
        with protocol.FileLock(self.lock, blocking=False):
            if os.path.lexists(self.request) or os.path.lexists(self.transition.path):
                raise Refused("busy")
            record = protocol.read_json_file(self.record) or {}
            current = record.get("current")
            if not protocol.is_full_commit(current) or not protocol.is_full_commit(target):
                raise Refused("request")
            self._settings()
            self.guard = record.pop("guard", {})
            if not self.guard or self.guard.get("bridge"):
                raise Refused("bridge")
            if self.guard.get("shape"):
                self.runtime.shapes[self.guard["schema"]] = self.guard["shape"]
            self.runtime.managed = self.runtime.guarded = True
            self.view = {**record, "release_tag": tag, "target": target}
            self.runtime.verify(current)
            self.runtime.preflight(current)
            if tag:
                self._confirmed(target)
                self.source.obtain_tag(tag, target)
            elif not self.source.is_ancestor(target, self.source.fetch()):
                raise Refused("changed")
            info, kind = self._plan(current, target, operator=True)
            if kind not in ("fast", "chain"):
                raise Refused(kind)
            token = self._token(kind, info)
            print(f"{current} → {target} ({tag or self.source.branch})")
            print("更新会暂停收发，部分平台可能漏收消息。")
            if info.get("runtime_changed"):
                print("将准备并更换运行镜像。")
            if self.runtime.chain:
                print("先备份并演练恢复。改库后不能直接回退旧程序。")
                print(
                    " → ".join([self.guard["schema"], *(s["revision"] for s in self.runtime.chain)])
                )
            for effect in info.get("effects", []):
                print(channel.EFFECTS[effect])
            if not confirm:
                print("核对影响后，在同一命令后追加 --confirm", token)
                print("若旧版网页无法发起，还可追加 --execute 由宿主直接执行。")
                return
            if confirm != token:
                raise Refused("changed")
            protocol.atomic_write_json(
                self.consent,
                {
                    "current": current,
                    "target": target,
                    "scope": self._scope(),
                    "tag": tag,
                    "token": token,
                },
                mode=0o600,
            )
            if not execute:
                print("已记录本次影响。启动执行器后在网页重新检查更新。")
                return
            self._accept(kind, info)
            self.emit("upgrade_ready" if kind == "chain" else "available", **info)
        # process takes the installation lock and repeats all checks. The
        # exclusive executor lock spans both parts of this operator command.
        self.process(
            {
                "generation": self.view["generation"],
                "current": current,
                "target": target,
                "created_at": protocol.iso_now(),
                "action": "upgrade" if kind == "chain" else "apply",
            },
            operator=True,
        )

    def _needs_checks(self, current: str, target: str) -> bool:
        return bool(current != target and self.guard and not self.guard.get("bridge"))

    def _check_result(self, old: str, target: str, web: bool) -> tuple[str, str]:
        return git_checks.assess(
            self.source, old, target, web, self.config.get("validated_updates", {})
        )

    def _impact(self, current: str, target: str) -> tuple[dict[str, Any], str]:
        self.runtime.chain = []
        self.runtime.graph = None
        self.runtime.next_commit = target
        base = git_plan.BASE if self.guard.get("bridge") else current
        info = self.source.changes(base, target)
        if self.guard.get("bridge"):
            if (
                self.guard["bridge"] != current
                or self.guard["scope"] != self._scope()
                or self.guard["successor"] != target
            ):
                return info, "bridge_target"
            if git_plan.classify(self.source, base, target, bridge=True) != "daily":
                return info, "bridge_target"
            actual = git_backup.database(self.runtime, self.guard["cluster"])[1]
            if actual != self.guard["schema"]:
                return info, "database"
            if actual == git_schema.BEFORE:
                git_backup.RecoveryPoint(self.runtime, current)
            info.update(migration=git_schema.AFTER, web_changed=True)
            return info, "daily"
        start = self.guard.get("schema")
        managed = start == git_schema.BEFORE or git_schema.valid_head(start)
        if not managed:
            kind = git_plan.classify(self.source, current, target)
        else:
            try:
                impact, kind = git_plan.managed(
                    self.source,
                    current,
                    target,
                    fixed_layout=bool(self.config.get("compose_files")),
                )
            except Refused as exc:
                return info, exc.code
            info.update(impact)
            if kind == "schema_unknown":
                return info, "schema"
        if managed and (kind == "schema" or info.get("has_migrations")):
            try:
                graph = git_chain.reviewed_graph(self.source, target, start)
                if graph:
                    chain, self.runtime.graph = graph
                    steps = [s["revision"] for s in chain]
                    info["migration_steps"] = steps
                    effects = info.setdefault("effects", [])
                    if "0178_followup" in steps:
                        effects.append("drafts")
                    if "0181_commitment_clock" in steps:
                        effects.append("reminders")
                else:
                    chain = git_chain.plan(
                        self.source,
                        current,
                        target,
                        start,
                        self.config.get("approved_migrations", {}),
                    )
                self.runtime.chain = chain
                info.update(migration=chain[-1]["revision"], migration_count=len(chain))
                if git_backup.database(self.runtime, self.guard["cluster"])[1] != start:
                    raise Refused("database")
                git_backup.RecoveryPoint(self.runtime, current)
            except Refused as exc:
                blockers = info.setdefault("blockers", [])
                if exc.code not in blockers:
                    blockers.append(exc.code)
            return info, (info.get("blockers") or ["chain"])[0]
        if kind == "fast" and current != target:
            paths = [path for path in INPUTS if path != "README.md"]
            if managed:
                paths = ["src", "connectors", git_plan.WEB, *git_environment.RUNTIME]
            if not self.source.git("diff", "--name-only", current, target, "--", *paths):
                info["unchanged"] = True
                return info, "unchanged"
        return info, kind

    def _decision(self, kind: str, info: dict[str, Any]) -> dict[str, Any]:
        return {
            "kind": kind,
            "scope": self._scope(),
            "current": self.view["current"],
            "target": self.runtime.next_commit,
            "release_tag": self.view.get("release_tag"),
            "guard": self.guard.copy(),
            "deployment": self.runtime.deployment_id(images=True) if self.runtime.graph else None,
            "chain": self.runtime.chain,
            "graph": self.runtime.graph,
            # Observations can improve between check and apply. A blocking
            # result changes the decision kind and is rejected separately.
            "info": {k: v for k, v in info.items() if k != "checks"},
            "image": self.config.get("runtime_images", {}).get(self.runtime.next_commit)
            if info.get("runtime_changed")
            else None,
        }

    def _accept(self, kind: str, info: dict[str, Any]) -> None:
        decision = self._token(kind, info)
        if decision != self.accepted:
            self.plan_id = protocol.new_request_id()
            protocol.atomic_write_json(
                self.offer, {"plan_id": self.plan_id, "decision": decision}, mode=0o600
            )
        self.accepted = decision
        self.view["plan_id"] = self.plan_id

    def _pin(self, target: str, *, fetch: bool = False) -> None:
        self.failure = "fetch"
        tip = self.source.fetch() if fetch else self.source.branch_tip()
        if tip != target:
            raise Refused("changed")

    def _confirmed(self, target: str) -> None:
        """A confirmation selects a commit, never the subsequent tip of a moving branch."""
        self.failure = "fetch"
        if tag := self.view.get("release_tag"):
            if self.source.stable_tags().get(tag) != target:
                raise Refused("tag_changed")
        elif self.guard.get("bridge"):
            self._pin(target)
        elif self.source.branch_tip() != target:
            tip = self.source.fetch()
            if not self.source.is_ancestor(target, tip):
                raise Refused("changed")
            self.view["newer_available"] = tip != target

    def _catalog(self, current: str) -> list[dict[str, Any]]:
        seen = {current, *(row["commit"] for row in channel.history(self.view))}
        rows = []
        for tag, target in self.source.stable_tags().items():
            if target in seen:
                continue
            seen.add(target)
            self.source.obtain_tag(tag, target)
            forward = self.source.is_ancestor(current, target)
            if forward:
                # Selecting a forward release requests a separate plan. It never
                # enters the code-only restoration path.
                allowed = (
                    bool(self.guard) or git_plan.classify(self.source, current, target) == "fast"
                )
            else:
                allowed = target != self.runtime.original and self.source.can_restore(
                    current, target
                )
            rows.append(
                {
                    "tag": tag,
                    "commit": target,
                    "eligible": allowed,
                    **({"forward": True} if allowed and forward else {}),
                }
            )
            if len(rows) == channel.RELEASE_LIMIT:
                break
        return rows

    def _pin_release(self, current: str, target: str) -> str:
        self.failure = "fetch"
        row = next(
            r for r in channel.releases(self.view) if r["commit"] == target and r["eligible"]
        )
        tag = row["tag"]
        if self.source.stable_tags().get(tag) != target:
            raise Refused("tag_changed")
        if target == self.runtime.original or not self.source.can_restore(current, target):
            raise Refused("incompatible")
        return str(tag)

    def _replace(self, old: str, target: str, *, first: bool = False, task: str = "") -> None:
        # Keep the old snapshot intact until both services and the actual Web
        # assets pass verification. No git operation changes live files.
        self.failure = "runtime"
        self.runtime.preflight(old)
        self.runtime.verify(old)
        if first:
            self.runtime.managed = True
        self.runtime.preflight(target)
        if self.view.get("action") == "restore":
            self._pin_release(old, target)
        elif self.view.get("action") != "rollback":
            if self.view.get("action") in ("apply", "upgrade") and self._needs_checks(old, target):
                status, refusal = self._check_result(old, target, self.view["web_changed"])
                self.view["checks"] = status
                if refusal:
                    raise Refused(refusal)
            if self.view.get("action") in ("apply", "upgrade") and not first:
                self._confirmed(target)
            else:
                self._pin(target)
        self.failure = "runtime"
        if self.guard:
            self.transition.execute(old, target, task)
            back = self.view.get("action") in ("rollback", "restore")
            self.emit("rolled_back" if back else "succeeded", releases=None)
            return
        self.emit("switching")
        try:
            self.runtime.switch(target)
            self.emit("verifying")
            self.runtime.wait_ready(target)
            self._record(target, None if first else old)
        except Exception as exc:
            LOG.warning("activation failed (%s), restoring previous deployment", type(exc).__name__)
            try:
                self.emit("reverting")
            except (OSError, protocol.ProtocolError):
                LOG.error("status write failed during recovery")
            try:
                if first:
                    self.runtime.managed = False
                self.runtime.switch(old)
                self.runtime.wait_ready(old)
            except Exception as recovery:
                raise Refused("recovery") from recovery
            raise Refused("recovered") from exc
        back = self.view.get("action") in ("rollback", "restore")
        self.emit("rolled_back" if back else "succeeded", releases=None)

    def bootstrap(self, target: str) -> None:
        """One-time operator action to load the Git-aware API and frontend."""
        with protocol.FileLock(self.lock, blocking=False):
            if self.record.exists() or not protocol.is_full_commit(target):
                raise Refused("incompatible")
            old = self.runtime.original
            self.runtime.verify(old)
            self._pin(target, fetch=True)
            self.source.changes(old, target)
            # The initial installation may introduce this host tool, but must
            # not change the runtime image, dependencies, schema or entrypoint.
            if not self.source.compatible(old, target, bootstrap=True):
                raise Refused("incompatible")
            self.source.prepare(target, None)
            self.view = {"current": old, "target": target, "action": "apply"}
            try:
                self._replace(old, target, first=True)
            finally:
                self.runtime.managed = self.record.exists()

    def _prepare(self, old: str, target: str, info: dict[str, Any]) -> None:
        self.emit("building" if info["web_changed"] else "preparing", **info)
        self.failure = "build" if info["web_changed"] else "prepare"
        if (
            info.get("runtime_changed")
            or info.get("builder_changed")
            or git_environment.record(self.source, old)
        ):
            self.failure = "dependencies"
            git_environment.prepare(self.runtime, old, target, info)
        else:
            self.source.prepare(target, None if info["web_changed"] else old)
        self.view["cache_hit"] = self.source.cache_hit

    def process(self, body: dict[str, Any], *, operator: bool = False) -> None:
        if os.path.lexists(self.transition.path):
            raise Refused("maintenance")
        created = protocol.seconds_since(body.pop("created_at", None))
        if created is None or not -5 <= created <= 60 or not channel.matches(body, self.view):
            raise Refused("request")
        old = self.view["current"]
        action = body["action"]
        target = body.get("target")
        release_tag = self.view.get("release_tag") if action in ("apply", "upgrade") else None
        self.failure = "runtime"
        self.runtime.chain = []
        with protocol.FileLock(self.lock, blocking=False):
            if os.path.lexists(self.transition.path):
                raise Refused("maintenance")
            if action not in ("check", "catalog", "inspect") and os.path.lexists(
                self.lock.parent / ".ling-maintenance.json"
            ):
                raise Refused("busy")
            if action != "preparation":
                self.view.update(
                    task_id=body["generation"],
                    release_summary=None,
                    blockers=[],
                    effects=[],
                    migration_steps=None,
                    has_migrations=False,
                )
            if action == "tools":
                self._pin(target)
                if (
                    self.source.remote != git_repository.DEFAULT
                    or not self.tool_tree
                    or git_supervisor.available(self.source.root, target) != self.tool_tree
                ):
                    raise Refused("host_tool")
                self.emit("preparing", action=action, reason=None, tools_ready=False)
                protocol.atomic_write_json(
                    self.source.root / "tool-request.json",
                    {"target": target, "tree": self.tool_tree, "current": old},
                    mode=0o600,
                )
                self.handoff = True
                return
            if action == "preparation":
                self.runtime.verify(old)
                settings = {"url": self.url, "enabled": body["enabled"], "scope": self._scope()}
                protocol.atomic_write_json(self.settings_file, settings, mode=0o600)
                self.auto_prepare = body["enabled"]
                self.emit(self.view["state"])
                return
            if action == "source":
                url = git_repository.normalize(body["url"]) or git_repository.DEFAULT
                self.runtime.verify(old)
                protocol.atomic_write_json(self.settings_file, {"url": url}, mode=0o600)
                self.source.select(url)
                self.accepted = ""
                protocol.remove_file(self.consent)
                self.url = url
                self.auto_prepare = False
                self.emit(
                    "idle",
                    tools_ready=False,
                    action=action,
                    releases=None,
                    reason=None,
                    prepared=False,
                    checked_at=None,
                    target=None,
                    subjects=[],
                    count=0,
                    web_changed=False,
                    runtime_changed=False,
                    builder_changed=False,
                    target_version=None,
                    migration_count=0,
                    migration=None,
                    unchanged=False,
                    cache_hit=False,
                    checks=None,
                    plan_id=None,
                    release_tag=None,
                    newer_available=False,
                )
                return
            self.emit(
                "checking" if action in ("check", "catalog") else "preparing",
                tools_ready=False,
                releases=self.view.get("releases") if action in ("stage", "restore") else None,
                target=target,
                prepared=False,
                action=action,
                reason=None,
                subjects=[],
                count=0,
                web_changed=False,
                runtime_changed=False,
                builder_changed=False,
                target_version=None,
                migration_count=0,
                migration=None,
                unchanged=False,
                cache_hit=False,
                checks=None,
                plan_id=None,
                release_tag=release_tag,
                newer_available=False,
            )
            if action not in ("check", "catalog", "stage"):
                self.runtime.verify(old)
            if action in ("stage", "restore"):
                row = next(r for r in channel.releases(self.view) if r["commit"] == target)
                if row.get("forward"):
                    if action != "stage":
                        raise Refused("request")
                    self.view["release_tag"] = row["tag"]
                    self._confirmed(target)
                    self.failure = "runtime"
                    info, kind = self._plan(old, target)
                    self._accept(kind, info)
                    self.view.update(info, checked_at=protocol.iso_now())
                    if kind == "unchanged":
                        self.emit("current")
                    elif kind in ("fast", "chain"):
                        self._prepare(old, target, info)
                        self._confirmed(target)
                        if not self._same_output(old, target, info):
                            self.emit(
                                "available" if kind == "fast" else "upgrade_ready", prepared=True
                            )
                    else:
                        self.emit("blocked", reason=kind)
                    return
                tag = self._pin_release(old, target)
                self.view["subjects"] = [tag]
                if action == "stage":
                    diff = self.source.changes(target, old)
                    self._prepare(old, target, {"web_changed": diff["web_changed"]})
                    self._pin_release(old, target)
                    self.emit("staged")
                else:
                    self.source.verify(target)
                    self._replace(old, target, task=body["generation"])
                return
            if action in ("check", "catalog"):
                self.failure = "fetch"
                if action == "catalog":
                    self.view["releases"] = self._catalog(old)
                try:
                    approval = self._approval(old) if action == "check" else {}
                    if approval:
                        candidate = approval["target"]
                        self.view["release_tag"] = approval.get("tag")
                        self._confirmed(candidate)
                        if self.view["release_tag"]:
                            self.source.obtain_tag(self.view["release_tag"], candidate)
                    else:
                        candidate = self.source.check_tip()
                except (Refused, OSError, subprocess.SubprocessError):
                    if action != "catalog":
                        raise
                    self.emit("blocked", reason="fetch")
                    return
                self.failure = "runtime"
                try:
                    info, kind = self._plan(old, candidate)
                except Refused as exc:
                    # A locally installed build can already contain the branch tip.
                    # Only discovery may report that fact. Keep pinned plans strict.
                    if (
                        exc.code != "diverged"
                        or approval
                        or self.guard.get("bridge")
                        or not self.source.is_ancestor(candidate, old)
                    ):
                        raise
                    self.accepted = ""
                    self.emit(
                        "current",
                        target=candidate,
                        checked_at=protocol.iso_now(),
                        reason="local_ahead",
                    )
                    return
                self._accept(kind, info)
                self.view.update(info, checked_at=protocol.iso_now(), target=candidate)
                if kind == "unchanged" or (candidate == old and kind == "fast"):
                    self.emit("current")
                elif kind in ("fast", "daily", "chain"):
                    if self.auto_prepare and action == "check":
                        self._prepare(old, candidate, info)
                        if approval:
                            self._confirmed(candidate)
                        else:
                            self._pin(candidate)
                        if self._same_output(old, candidate, info):
                            return
                    self.emit(
                        "upgrade_ready" if kind in ("daily", "chain") else "available",
                        prepared=self.auto_prepare and action == "check",
                    )
                else:
                    self.tool_tree = (
                        git_supervisor.available(self.source.root, candidate)
                        if self.source.remote == git_repository.DEFAULT
                        and not self.config.get("managed_layout")
                        and not self.guard.get("bridge")
                        else ""
                    )
                    self.emit("blocked", reason=kind, tools_ready=bool(self.tool_tree))
                return
            if action in ("apply", "upgrade"):
                self._confirmed(target)
                self.failure = "runtime"
                info, kind = self._plan(old, target, operator=operator)
                if kind in ("checks_required", "checks_failed", "checks_pending"):
                    self.view.update(info)
                    raise Refused(kind)
                if self.accepted != self._token(kind, info):
                    raise Refused("changed")
                if (action, kind) not in (
                    ("apply", "fast"),
                    ("upgrade", "daily"),
                    ("upgrade", "chain"),
                ):
                    raise Refused(kind if kind in channel.REASONS else "request")
                self._prepare(old, target, info)
                if self.runtime.graph and self._token(kind, info) != self.accepted:
                    raise Refused("changed")
                if self._same_output(old, target, info):
                    return
            else:
                self.source.verify(target)
            self._replace(old, target, task=body["generation"])
            protocol.remove_file(self.consent)

    def _same_output(self, old: str, target: str, info: dict[str, Any]) -> bool:
        if (
            info["web_changed"]
            and not info.get("runtime_changed")
            and not info.get("builder_changed")
            and not info.get("migration")
            and self.source.same_output(old, target)
        ):
            self.emit("current", unchanged=True, prepared=False)
            return True
        return False

    def _log_result(self, before: dict[str, Any], started: float) -> None:
        action = self.view.get("action")
        if action not in ("check", "apply", "upgrade", "rollback", "stage", "restore"):
            return
        if (
            action == "check"
            and self.view["state"] not in ("failed", "interrupted")
            and not self.view.get("prepared")
        ):
            return
        target = self.view.get("target")
        url = self.url
        if action == "rollback":
            url = next(
                (row["source_url"] for row in channel.history(before) if row["commit"] == target),
                None,
            )
        entry = {
            "task_id": self.view.get("task_id"),
            "current": before["current"],
            "target": target,
            "action": action,
            "state": self.view["state"],
            "at": protocol.iso_now(),
            "source_url": url,
            "reason": self.view.get("reason"),
            "duration_ms": round((time.monotonic() - started) * 1000),
            "timings_ms": {key: round(seconds * 1000) for key, seconds in self.timings.items()},
        }
        items = [
            entry,
            *(
                item
                for item in channel.jobs(self.status)
                if not entry["task_id"] or item.get("task_id") != entry["task_id"]
            ),
        ][: channel.JOB_LIMIT]
        protocol.atomic_write_json(self.status / channel.JOBS, {"items": items})

    def _queue_due_check(self) -> bool:
        if not self.auto_prepare or time.monotonic() < self.next_check:
            return False
        if (
            self.view.get("release_tag") and self.view["state"] in ("available", "upgrade_ready")
        ) or (self.view["state"] == "blocked" and self.view.get("reason") != "checks_pending"):
            return False
        if self.view["state"] in channel.ACTIVE | {
            "interrupted",
            "failed",
            "staged",
            "maintenance",
        }:
            return False
        return self._queue_check()

    def _queue_check(self) -> bool:
        try:
            channel.submit(
                self.request.parent,
                {
                    "action": "check",
                    "target": None,
                    "current": self.view["current"],
                    "generation": self.view["generation"],
                },
            )
        except FileExistsError:
            return False
        return True

    def once(self) -> bool:
        if not os.path.lexists(self.request) and not self._queue_due_check():
            return False
        started = time.monotonic()
        self.timings = {}
        self.phase_start = started
        before = self.view.copy()
        body = protocol.read_json_file(self.request) or {}
        try:
            self.process(body)
        except Exception as exc:
            reason = self.failure
            if isinstance(exc, Refused):
                reason = exc.code
            if isinstance(exc, protocol.ProtocolError):
                reason = "busy"
            LOG.warning("request stopped: %s (%s)", reason, type(exc).__name__)
            if os.path.lexists(self.transition.path) or reason == "maintenance":
                self.emit("maintenance", reason="maintenance")
            else:
                self.emit("interrupted" if reason == "recovery" else "failed", reason=reason)
        self.phase_start = None
        if body.get("action") == self.view.get("action") and self.view.get("reason") not in (
            "busy",
            "request",
        ):
            try:
                self._log_result(before, started)
            except (OSError, protocol.ProtocolError):
                LOG.warning("could not write Git update activity")
        self.next_check = time.monotonic() + CHECK_INTERVAL
        if not protocol.remove_file(self.request):
            raise Refused("request")
        return True

    def serve(self) -> None:
        trial = "LING_TRIAL_FD" in os.environ
        if trial and (os.path.lexists(self.transition.path) or os.path.lexists(self.request)):
            raise Refused("busy")
        if trial and os.environ.pop("LING_TOOL_SELECT_ONLY", None):
            with protocol.FileLock(self.lock, blocking=False):
                record = protocol.read_json_file(self.record) or {}
                self._settings()
                self.guard = record.get("guard", {})
                self.runtime.managed = True
                self.runtime.guarded = bool(self.guard)
                if self.guard.get("shape"):
                    self.runtime.shapes[self.guard["schema"]] = self.guard["shape"]
                self.source.verify(record["current"])
                self.runtime.preflight(record["current"])
                if (
                    self.guard
                    and git_backup.database(self.runtime, self.guard["cluster"])[1]
                    != self.guard["schema"]
                ):
                    raise Refused("database")
                if os.path.lexists(self.transition.path) or os.path.lexists(self.request):
                    raise Refused("busy")
                git_supervisor.notify_ready(True)
            return
        self.start()
        if trial:
            if self.view.get("reason") == "runtime" or self.view.get("state") == "maintenance":
                raise Refused("runtime")
            self.runtime.preflight(self.view["current"])
            if (
                self.guard
                and git_backup.database(self.runtime, self.guard["cluster"])[1]
                != self.guard["schema"]
            ):
                raise Refused("database")
            git_supervisor.notify_ready(True)
            self.emit("idle", action="tools", reason=None)
            # Handoff never starts an installation. Refresh what this tool can offer.
            self._queue_check()
        elif os.environ.pop("LING_TOOL_RESTORED", None):
            self.emit("failed", reason="tool_restored")

        # A normal stop finishes the already accepted task before releasing
        # executor.lock. Do not take another request during a handover.
        done = threading.Event()
        for sig in (signal.SIGINT, signal.SIGTERM):
            signal.signal(sig, lambda _signum, _frame: done.set())

        def pulse() -> None:
            while not done.wait(4):
                self.heartbeat()

        thread = threading.Thread(target=pulse, daemon=True)
        thread.start()
        while thread.is_alive() and not done.is_set():
            if self.view["state"] == "maintenance":
                # Keep the read-only status available until the operator stops
                # the service to resume. No pending request can reopen writers.
                try:
                    bind = self.transition.held_address()
                    task = self.transition.job.get("task", "")
                    with progress(bind, task, lambda: "maintenance"):
                        thread.join()
                except Exception as exc:
                    LOG.warning("maintenance status unavailable (%s)", type(exc).__name__)
                    thread.join()
                break
            if not self.once():
                time.sleep(0.5)
            if self.handoff and not done.is_set():
                raise SystemExit(git_supervisor.SWITCH)
        if not done.is_set():
            raise Refused("runtime")


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("config", type=Path)
    actions = parser.add_mutually_exclusive_group()
    actions.add_argument("--bootstrap", metavar="COMMIT")
    actions.add_argument("--attach", metavar="CURRENT")
    actions.add_argument("--bridge", metavar="COMMIT")
    actions.add_argument("--retarget", metavar="COMMIT")
    actions.add_argument("--resume", metavar="COMMIT")
    actions.add_argument("--plan", metavar="COMMIT")
    actions.add_argument("--clear-plan", action="store_true")
    actions.add_argument("--find-repair", action="store_true")
    parser.add_argument("--tag")
    parser.add_argument("--confirm", metavar="PLAN_ID")
    parser.add_argument("--execute", action="store_true")
    args = parser.parse_args()
    if (args.execute and not args.confirm) or ((args.tag or args.confirm) and not args.plan):
        parser.error("use --plan COMMIT [--tag TAG] [--confirm PLAN_ID [--execute]]")
    with args.config.open("rb") as stream:
        config = tomllib.load(stream)
    root = Path(config["root"])
    for name in ("root", "status", "requests", "install_lock", "initial_snapshot", "env_file"):
        if not Path(config[name]).is_absolute():
            parser.error(f"{name} requires an absolute path")
    if not all(protocol.directory_ready(Path(config[k])) for k in ("requests", "status", "root")):
        parser.error("create separate state, requests and status directories before starting")
    dirs = [Path(config[k]).resolve() for k in ("requests", "status", "root")]
    if any(a.is_relative_to(b) for i, a in enumerate(dirs) for j, b in enumerate(dirs) if i != j):
        parser.error("state, request and status paths must be separate")
    if not config["compose_files"] or not all(
        Path(f).is_absolute() for f in config["compose_files"]
    ):
        parser.error("provide the full ordered list of absolute Compose file paths")
    if not protocol.is_full_commit(config["initial_commit"]):
        parser.error("initial_commit requires a full commit ID")
    runtime_owner = (
        protocol.read_json_file(Path(config["env_file"]).parent / ".ling-runtime.json") or {}
    )
    if runtime_owner.get("maintainer") and not (args.find_repair or args.retarget or args.resume):
        parser.error("此实例由维护容器接管，请使用 ling 管理命令")
    if runtime_owner.get("maintainer"):
        config.update(
            compose_files=[
                p for p in runtime_owner["files"] if p != runtime_owner.get("git_overlay")
            ],
            managed_layout=runtime_owner["layout"],
        )
    elif runtime_owner.get("restore"):
        config["compose_files"] = runtime_owner["files"]
    with protocol.FileLock(root / "executor.lock", blocking=False):
        source = GitSource(
            root,
            config.get("repository", git_repository.DEFAULT),
            config["branch"],
            config["builder"],
        )
        executor = Executor(config, source, ComposeRuntime(config, source))
        if args.bootstrap:
            executor.bootstrap(args.bootstrap)
        elif args.attach:
            executor.attach(args.attach)
        elif args.bridge:
            executor.bridge(args.bridge)
        elif args.clear_plan:
            executor.clear_plan()
        elif args.find_repair:
            executor.find_repair()
        elif args.plan:
            try:
                executor.review(args.plan, args.tag, args.confirm, args.execute)
            except Refused as exc:
                parser.error(channel.REASONS.get(exc.code, exc.code))
        elif args.retarget or args.resume:
            executor.maintain(args.retarget or args.resume, resume=bool(args.resume))
        else:
            executor.serve()


if __name__ == "__main__":
    main()
