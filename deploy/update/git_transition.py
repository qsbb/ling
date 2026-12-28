"""A durable handoff. Only the host ever writes the journal and startup permit."""

from __future__ import annotations

import os
from typing import TYPE_CHECKING, Any

from ling.updates import protocol

from . import git_backup as backup
from . import git_schema as schema
from .git_plan import BASE
from .git_progress import progress
from .git_source import Refused

if TYPE_CHECKING:
    from .git_executor import Executor


class Transition:
    def __init__(self, executor: Executor):
        self.host = executor
        self.runtime = executor.runtime
        self.path = executor.source.root / "transition.json"
        self.permit = executor.source.root / "startup" / "permit.json"
        self.job: dict[str, Any] = {}

    def _save(self, phase: str) -> None:
        self.job["phase"] = phase
        protocol.atomic_write_json(self.path, self.job, mode=0o600)
        self.host.emit(phase)

    def _grant(self, commit: str, revision: str, mode: str) -> None:
        protocol.atomic_write_json(
            self.permit,
            {
                "commit": commit,
                "schema": revision,
                **(
                    {"shape": self.runtime.shapes[revision]}
                    if revision in self.runtime.shapes
                    else {}
                ),
                "cluster": self.job["cluster"],
                "task": self.job["task"],
                "mode": mode,
            },
            mode=0o644,
        )

    def _finish(self) -> None:
        if self.job.get("replaced"):
            receipt = self.path.with_name("repair-" + self.job["task"] + ".json")
            protocol.atomic_write_json(receipt, {**self.job, "phase": "succeeded"}, mode=0o600)
        if not protocol.remove_file(self.path):
            raise Refused("maintenance")

    def held_address(self) -> tuple[str, int] | None:
        """Only rebind the API port previously verified for this exact job."""
        job = protocol.read_json_file(self.path) or {}
        if job.get("phase") != "held" or not protocol.is_request_id(job.get("task")):
            return None
        cfg = self.runtime.config
        address = cfg.get("maintenance_bind")
        if not address or job.get("progress") != [address, int(cfg["port"])]:
            return None
        self.runtime.check_stopped(require_clean_exit=False)
        self.job = job
        return address, int(cfg["port"])

    def _hold(self) -> None:
        """Preserve the current data until the operator resumes or selects a compatible repair."""
        if self.job["action"] != "upgrade":
            self.job["destination"] = self.job["previous"]
            if shape := self.runtime.shapes.get(self.job["previous"]):
                self.job["shape"] = shape
        self.job.update(phase="held", may_have_opened=True)
        try:
            protocol.atomic_write_json(self.path, self.job, mode=0o600)
        finally:
            try:
                self._grant(self.job["target"], self.job.get("destination", schema.AFTER), "closed")
            finally:
                self.runtime.stop_writers()

    def _load_shape(self) -> str:
        head = self.job.get("destination", schema.AFTER)
        if head not in (schema.BEFORE, schema.AFTER):
            if not schema.valid_head(head) or not self.job.get("shape"):
                raise Refused("maintenance")
            self.runtime.shapes[head] = self.job["shape"]
        return head

    def _held(self) -> str:
        h = self.host
        job = self.job = protocol.read_json_file(self.path) or {}
        destination = self._load_shape()
        if (
            job.get("phase") != "held"
            or job.get("action") not in ("upgrade", "apply", "rollback", "restore")
            or not protocol.is_full_commit(job.get("target"))
            or not protocol.is_request_id(job.get("task"))
            or h._scope() != job["scope"]
            or (job.get("binding") and self.runtime.deployment_id() != job["binding"])
            or (job["action"] != "upgrade" and destination != job["previous"])
            or h.view["current"] != job["old"]
            or (
                h.guard.get("bridge")
                and (
                    h.guard.get("bridge") != job["old"] or h.guard.get("successor") != job["target"]
                )
            )
            or (not h.guard.get("bridge") and h.guard.get("schema") != job["previous"])
            or h.guard.get("cluster") != job["cluster"]
            or backup.database(self.runtime, job["cluster"])[1] != destination
        ):
            raise Refused("maintenance")
        return destination

    def repair(self, target: str) -> None:
        """Replace only the program of a held job. Never replay its migration or restore data."""
        h = self.host
        destination = self._held()
        failed = self.job["target"]
        if (
            h.guard.get("bridge")
            or not protocol.is_full_commit(target)
            or target == failed
            or os.path.lexists(h.request)
        ):
            raise Refused("maintenance")
        self.runtime.check_stopped(require_clean_exit=False)
        if not h.source.is_ancestor(target, h.source.fetch()):
            raise Refused("changed")
        h.source.verify(failed)
        original = h.guard
        try:
            h.guard = {**original, "schema": destination, "shape": self.job.get("shape")}
            info, kind = h._plan(failed, target)
            if kind != "fast" or self.runtime.chain:
                raise Refused("schema" if kind == "chain" else kind)
            decision = h._decision(kind, info)
            h.view.update(target=target, action="apply")
            h._prepare(failed, target, info)
            h._confirmed(target)
            info, kind = h._plan(failed, target)
            if kind != "fast" or decision != h._decision(kind, info):
                raise Refused("changed")
        finally:
            h.guard = original
        self.runtime.check_stopped(require_clean_exit=False)
        self.runtime.preflight(target)
        if self._held() != destination or self.job["target"] != failed:
            raise Refused("maintenance")
        # The successor and its predecessor survive a crash before check/open.
        previous = {"target": failed, "subject": self.job["subject"], "at": protocol.iso_now()}
        self.job.setdefault("replaced", []).append(previous)
        self.job.update(target=target, subject=(info.get("subjects") or [""])[0])
        if self.job["action"] != "upgrade":
            self.job["action"] = "apply"
        protocol.atomic_write_json(self.path, self.job, mode=0o600)
        self.resume(target)

    def resume(self, target: str) -> None:
        h = self.host
        destination = self._held()
        job = self.job
        if job["target"] != target:
            raise Refused("maintenance")
        h.view.update(target=target, action=job["action"], subjects=[job["subject"]])
        backup.install_boot(self.runtime)
        # A second interruption, even while waiting for the new check permit,
        # cannot undo writes from the first attempt.
        job["may_have_opened"] = True
        try:
            self._activate(target, destination)
            self._commit(destination)
        except Exception as exc:
            self._hold()
            raise Refused("maintenance") from exc
        self._finish()

    def _activate(self, commit: str, revision: str) -> None:
        self.host.source.verify(commit)
        self._grant(commit, revision, "check")
        self.runtime.switch(commit)
        self.runtime.wait_checked(commit, self.job["task"])
        self.runtime.preflight(commit)
        # Durable intent first. After this boundary assume business writes are possible.
        self._save("verifying")
        self._grant(commit, revision, "open")
        self.runtime.wait_ready(commit)

    def _commit(self, revision: str) -> None:
        h, job = self.host, self.job
        guard = {"cluster": job["cluster"], "schema": revision}
        if revision in self.runtime.shapes:
            guard["shape"] = self.runtime.shapes[revision]
        if job["action"] == "bridge":
            guard.update(bridge=job["target"], successor=job["successor"], scope=job["scope"])
        h.guard = guard
        if job["action"] == "attach":
            record = protocol.read_json_file(h.record)
            if not record or record["current"] != job["target"]:
                raise Refused("maintenance")
            protocol.atomic_write_json(h.record, {**record, "guard": guard}, mode=0o600)
            return
        h._record(job["target"], None if job["action"] == "bridge" else job["old"])

    def execute(self, old: str, target: str, task: str, *, successor: str | None = None) -> None:
        h = self.host
        if os.path.lexists(self.path):
            raise Refused("maintenance")
        action = "bridge" if successor else h.view["action"]
        cluster, previous = backup.database(self.runtime, h.guard.get("cluster"))
        if previous != h.guard.get("schema", schema.BEFORE):
            raise Refused("database")
        point = None
        chain = self.runtime.chain if action == "upgrade" else []
        if chain and previous != chain[0]["previous"]:
            raise Refused("database")
        if action == "upgrade" and (previous == schema.BEFORE or chain):
            point = backup.RecoveryPoint(self.runtime, old)
        bind = self.runtime.progress_address() if action == "upgrade" else None
        backup.install_boot(self.runtime)
        self.job = dict(
            task=task,
            progress=bind,
            old=old,
            target=target,
            action=action,
            cluster=cluster,
            previous=previous,
            successor=successor,
            scope=h._scope(),
            binding=self.runtime.deployment_id(),
            subject=(h.view.get("subjects") or [""])[0],
        )
        if chain:
            self.job["destination"] = chain[-1]["revision"]
            self.job["steps"] = [step["revision"] for step in chain]
        if h.accepted:
            self.job["plan_id"] = h.plan_id
            self.job["confirmation"] = h._token(h.accepted["kind"], h.accepted["info"])
        self._save("stopping")
        try:
            self._grant(old, previous, "closed")
            self.runtime.stop_writers()
            revision = previous
            if point:
                with progress(bind, task, lambda: self.job["phase"]):
                    self._save("backing_up")
                    point.save(task)
                    self._save("drilling")
                    point.drill(task)
                    if chain:
                        self.job["shape"] = point.expected
                        self._load_shape()
                    self._save("migrating")
                    point.migrate(target, cluster)
                    revision = backup.database(self.runtime, cluster)[1]
                    if revision != self.job.get("destination", schema.AFTER):
                        raise Refused("database")
            self._save("starting")
            self._activate(target, revision)
            self._commit(revision)
        except Exception as exc:
            if (
                action in ("upgrade", "apply", "restore", "rollback")
                and self.job["phase"] == "verifying"
            ):
                self._hold()
                raise Refused("maintenance") from exc
            reason = self.reconcile()
            if reason:
                raise Refused(reason) from exc
        else:
            # After recording success, a failed unlink only needs cleanup on
            # restart. Keep the verified service and its open permit intact.
            self._finish()

    def reconcile(self) -> str | None:
        """Never replay a migration. The database and startup gate decide what can run."""
        try:
            return self._reconcile()
        except Exception as exc:
            if (
                self.job.get("phase") in ("verifying", "held")
                and self.job.get("action") in ("upgrade", "apply", "restore", "rollback")
                and (
                    (
                        self.job.get("old") == self.host.guard.get("bridge")
                        and self.job.get("target") == self.host.guard.get("successor")
                    )
                    or (
                        (self.job.get("destination") or self.job.get("action") != "upgrade")
                        and self.host.view["current"] == self.job.get("old")
                    )
                )
            ):
                self._hold()
            raise Refused("maintenance") from exc

    def _reconcile(self) -> str | None:
        h = self.host
        job = self.job = protocol.read_json_file(self.path) or {}
        old, target, phase = job["old"], job["target"], job["phase"]
        if (
            not protocol.is_request_id(job["task"])
            or not protocol.is_full_commit(target)
            or not protocol.is_full_commit(old)
            or job["action"] not in {"attach", "bridge", "upgrade", "apply", "restore", "rollback"}
            or phase
            not in {
                "stopping",
                "backing_up",
                "drilling",
                "migrating",
                "starting",
                "verifying",
                "reverting",
            }
            or h.view["current"] not in (old, target)
            or job["scope"] != h._scope()
            or (job.get("binding") and self.runtime.deployment_id() != job["binding"])
        ):
            raise Refused("maintenance")
        destination = job.get("destination", schema.AFTER)
        if job.get("shape"):
            self._load_shape()
        cluster, actual = backup.database(self.runtime, job["cluster"])
        if (
            job.get("destination")
            and job["action"] == "upgrade"
            and actual != job["previous"]
            and (actual != destination or phase != "verifying")
        ):
            # No generic proof that the previous writer can handle a new schema.
            # Only the exact checked target may be reopened after COMMIT.
            self._hold()
            raise Refused("maintenance")
        permit = protocol.read_json_file(self.permit) or {}
        h.view.update(target=target, action=job["action"], subjects=[job["subject"]])
        if job.get("may_have_opened") and (phase != "verifying" or permit.get("mode") != "open"):
            raise Refused("maintenance")
        if phase == "verifying" and (
            permit.get("task") != job["task"]
            or permit.get("schema") != actual
            or permit.get("cluster") != cluster
            or permit.get("commit") != target
            or permit.get("mode") not in ("open", "check")
            or (job["action"] == "upgrade" and actual != destination)
        ):
            raise Refused("maintenance")
        if phase == "verifying" and permit["mode"] == "open":
            self.runtime.guarded = True
            try:
                self.runtime.wait_ready(target)
            except Exception:
                if job["action"] in ("upgrade", "apply", "restore", "rollback") or (
                    h.view["current"] == target and (job["action"] != "attach" or h.guard)
                ):
                    # No implicit rollback once the new schedule may have been written.
                    raise
            else:
                if h.view["current"] != target or job["action"] == "attach":
                    self._commit(actual)
                self._finish()
                return None
        if h.view["current"] != old:
            raise Refused("maintenance")
        if job.get("destination") and actual != job["previous"]:
            self._hold()
            raise Refused("maintenance")
        if actual != job["previous"] and not (
            job["action"] == "upgrade"
            and h.guard.get("bridge") == old
            and job["previous"] == schema.BEFORE
            and actual == schema.AFTER
            and phase in {"migrating", "starting", "verifying", "reverting"}
        ):
            raise Refused("maintenance")
        if (
            job["action"] == "upgrade"
            and "destination" not in job
            and (h.guard.get("bridge") != old or h.guard.get("successor") != target)
        ):
            raise Refused("maintenance")
        if job["action"] == "attach" and (
            old != target or (actual != schema.BEFORE and not schema.valid_head(actual))
        ):
            raise Refused("maintenance")
        if job["action"] == "bridge" and old != BASE:
            raise Refused("maintenance")
        # Only the verified 0171 bridge may reopen with 0172 before first use.
        self._save("reverting")
        h.source.verify(old)
        self.runtime.guarded = job["action"] not in ("bridge", "attach")
        if self.runtime.guarded:
            self._grant(old, actual, "open")
        self.runtime.switch(old)
        self.runtime.wait_ready(old)
        if actual != job["previous"]:
            data = protocol.read_json_file(h.record)
            if not data or data["current"] != old:
                raise Refused("maintenance")
            h.guard = {**data["guard"], "schema": actual}
            protocol.atomic_write_json(h.record, {**data, "guard": h.guard}, mode=0o600)
        self._finish()
        if job["action"] == "upgrade" and actual == schema.AFTER and not job.get("destination"):
            return "schema_recovered"
        if phase in ("backing_up", "drilling"):
            return "backup"
        if phase == "migrating":
            return "migration_failed"
        return "stopped" if phase == "stopping" else "recovered"
