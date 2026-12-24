"""Host-only Git update worker. Run as a separate service, never in the API process."""

from __future__ import annotations

import argparse
import hashlib
import logging
import os
import threading
import time
import tomllib
from pathlib import Path
from typing import Any

from ling.updates import git_channel as channel
from ling.updates import git_repository, protocol

from .git_runtime import ComposeRuntime
from .git_source import GitSource, Refused, manifest

LOG = logging.getLogger(__name__)
CHECK_INTERVAL = 300


class Executor:
    def __init__(self, config: dict[str, Any], source: GitSource, runtime: ComposeRuntime):
        self.source = source
        self.runtime = runtime
        self.status = Path(config["status"])
        self.request = Path(config["requests"]) / channel.REQUEST
        self.lock = Path(config["install_lock"])
        self.instance = protocol.new_request_id()
        self.record = source.root / "deployment.json"
        self.settings_file = source.root / "git-settings.json"
        # Never project a host-configured SSH URL, path or private clone credential.
        self.url = git_repository.DEFAULT if source.remote == git_repository.DEFAULT else None
        self.auto_prepare = False
        self.next_check = time.monotonic() + CHECK_INTERVAL
        self.view: dict[str, Any] = {}
        self.failure = "runtime"

    def emit(self, state: str, **fields: Any) -> None:
        self.view.setdefault("releases", None)
        self.view.update(
            fields,
            instance=self.instance,
            state=state,
            branch=self.source.branch,
            source_url=self.url,
            auto_prepare=self.auto_prepare,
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

    def start(self) -> None:
        record = protocol.read_json_file(self.record)
        if not record or not protocol.is_full_commit(record.get("current")):
            raise Refused("runtime")
        old = protocol.read_json_file(self.status / channel.STATE) or {}
        interrupted = old.get("state") in channel.ACTIVE or os.path.lexists(self.request)
        self._settings()
        self.runtime.managed = True
        self.view = record
        try:
            self.runtime.verify(record["current"])
        except Exception:
            self.emit("interrupted", reason="runtime")
        else:
            self.emit(
                "interrupted" if interrupted else "idle",
                reason="interrupted" if interrupted else None,
            )
        # Never replay work that was pending when the host process stopped.
        protocol.remove_file(self.request)
        self.heartbeat()

    def _record(self, current: str, previous: str | None) -> None:
        history = channel.history(self.view)
        if self.view.get("action") == "rollback":
            entry = next(row for row in history if row["commit"] == current)
        else:
            subjects = self.view.get("subjects") or [""]
            entry = {"commit": current, "subject": subjects[0][:80], "source_url": self.url}
        older = []
        if previous:
            older = [self.view.get("active_entry", {"commit": previous})]
            older.extend(row for row in history if row["commit"] not in (current, previous))
        data = {
            "active_entry": {**entry, "activated_at": protocol.iso_now()},
            "history": older[: channel.HISTORY_LIMIT],
            "current": current,
            "previous": previous,
            "manifest": manifest(self.runtime.path(current)),
        }
        protocol.atomic_write_json(self.record, data, mode=0o600)
        self.view.update(data)

    def _pin(self, target: str) -> None:
        self.failure = "fetch"
        if self.source.fetch() != target:
            raise Refused("changed")

    def _catalog(self, current: str) -> list[dict[str, Any]]:
        seen = {current, *(row["commit"] for row in channel.history(self.view))}
        rows = []
        for tag, target in self.source.stable_tags().items():
            if target in seen:
                continue
            seen.add(target)
            allowed = target != self.runtime.original and self.source.can_restore(current, target)
            rows.append({"tag": tag, "commit": target, "eligible": allowed})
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

    def _replace(self, old: str, target: str, *, first: bool = False) -> None:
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
            self._pin(target)
        self.failure = "runtime"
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
            self._pin(target)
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
        self.source.prepare(target, None if info["web_changed"] else old)

    def process(self, body: dict[str, Any]) -> None:
        created = protocol.seconds_since(body.pop("created_at", None))
        if created is None or not -5 <= created <= 60 or not channel.matches(body, self.view):
            raise Refused("request")
        old = self.view["current"]
        action = body["action"]
        target = body.get("target")
        self.failure = "runtime"
        with protocol.FileLock(self.lock, blocking=False):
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
                self.url = url
                self.auto_prepare = False
                self.emit(
                    "idle",
                    action=action,
                    releases=None,
                    reason=None,
                    prepared=False,
                    checked_at=None,
                    target=None,
                    subjects=[],
                    count=0,
                    web_changed=False,
                )
                return
            self.emit(
                "checking" if action in ("check", "catalog") else "preparing",
                releases=self.view.get("releases") if action in ("stage", "restore") else None,
                target=target,
                prepared=False,
                action=action,
                reason=None,
                subjects=[],
                count=0,
                web_changed=False,
            )
            self.runtime.verify(old)
            if action in ("stage", "restore"):
                tag = self._pin_release(old, target)
                self.view["subjects"] = [tag]
                if action == "stage":
                    diff = self.source.changes(target, old)
                    self._prepare(old, target, {"web_changed": diff["web_changed"]})
                    self._pin_release(old, target)
                    self.emit("staged")
                else:
                    self.source.verify(target)
                    self._replace(old, target)
                return
            if action in ("check", "catalog"):
                self.failure = "fetch"
                candidate = self.source.fetch()
                info = self.source.changes(old, candidate)
                self.view.update(info, checked_at=protocol.iso_now(), target=candidate)
                if action == "catalog":
                    self.view["releases"] = self._catalog(old)
                if candidate == old:
                    self.emit("current")
                elif self.source.compatible(old, candidate):
                    if self.auto_prepare and action == "check":
                        self._prepare(old, candidate, info)
                        self._pin(candidate)
                    self.emit("available", prepared=self.auto_prepare and action == "check")
                else:
                    self.emit("blocked", reason="incompatible")
                return
            if action == "apply":
                self._pin(target)
                info = self.source.changes(old, target)
                if not self.source.compatible(old, target):
                    raise Refused("incompatible")
                self._prepare(old, target, info)
            else:
                self.source.verify(target)
            self._replace(old, target)

    def _log_result(self, before: dict[str, Any], started: float) -> None:
        action = self.view.get("action")
        if action not in ("check", "apply", "rollback", "stage", "restore"):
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
            "current": before["current"],
            "target": target,
            "action": action,
            "state": self.view["state"],
            "at": protocol.iso_now(),
            "source_url": url,
            "reason": self.view.get("reason"),
            "duration_ms": round((time.monotonic() - started) * 1000),
        }
        items = [entry, *channel.jobs(self.status)][: channel.JOB_LIMIT]
        protocol.atomic_write_json(self.status / channel.JOBS, {"items": items})

    def _queue_due_check(self) -> bool:
        if not self.auto_prepare or time.monotonic() < self.next_check:
            return False
        if self.view["state"] in channel.ACTIVE | {"interrupted", "failed", "blocked", "staged"}:
            return False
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
            self.emit("interrupted" if reason == "recovery" else "failed", reason=reason)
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
        self.start()

        def pulse() -> None:
            while True:
                time.sleep(4)
                self.heartbeat()

        thread = threading.Thread(target=pulse, daemon=True)
        thread.start()
        while thread.is_alive():
            if not self.once():
                time.sleep(0.5)
        raise Refused("runtime")


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("config", type=Path)
    parser.add_argument("--bootstrap", metavar="COMMIT")
    args = parser.parse_args()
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
        else:
            executor.serve()


if __name__ == "__main__":
    main()
