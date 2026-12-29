"""Switch a managed source build or immutable release without replacing the database.

Only the installed tool controls Compose. The target application may be run
offline to check its metadata, never with the socket or maintenance files.
"""

from __future__ import annotations

import json
import os
import re
import shutil
from collections.abc import Callable
from contextlib import nullcontext
from pathlib import Path
from uuid import uuid4

from deploy.backup import portable
from deploy.backup.restore_full import (
    Stack,
    container_environment,
    database_guard,
    docker,
    inspect_container,
    local_image_id,
    verify_deployment,
    verify_rollback_target,
    wait_for,
    write_private,
)
from deploy.maintenance import layout
from deploy.maintenance.installation import inputs_digest, read_runtime, runtime_file
from deploy.maintenance.journal import Journal, digest_file
from deploy.update import git_backup, git_chain, git_schema
from deploy.update.git_source import MANIFEST, Refused

from ling.backup_restore import BackupError
from ling.updates import protocol

PROBE = """
import json,os,sys
from pathlib import Path
from alembic.script import ScriptDirectory
from ling import __version__
from ling import worker,app
script=ScriptDirectory('/app/migrations')
print(json.dumps(dict(version=__version__, commit=os.environ.get("LING_COMMIT",""),
    migration=script.get_current_head(), steps=[x.revision.revision for x in script._upgrade_revs('head',(sys.argv[1],))])))
"""


def offline(image: str, entrypoint: str, *args: str, output: Path | None = None) -> str:
    return docker(
        "run",
        "--rm",
        "--pull",
        "never",
        "--network",
        "none",
        "--read-only",
        "--tmpfs",
        "/tmp",
        "--cap-drop",
        "ALL",
        "--security-opt",
        "no-new-privileges",
        "-e",
        "LING_DATABASE_URL=postgresql+asyncpg://ling@127.0.0.1:5432/ling",
        "--entrypoint",
        entrypoint,
        image,
        *args,
        output=output,
        timeout=120,
    )


def materialize(image: str, location: str, folder: Path) -> None:
    archive = folder.with_suffix(".tar")
    folder.parent.mkdir(parents=True, exist_ok=True)
    try:
        offline(image, "tar", "-C", location, "-cf", "-", ".", output=archive)
        portable.unpack_folder(archive, folder)
    finally:
        archive.unlink(missing_ok=True)


def migration_plan(
    start: str, target: dict, previous: Path, versions: Path
) -> tuple[list, dict | None]:
    """Same revision needs no migration. Modified history needs independent evidence."""
    steps = target["steps"]
    digest = git_schema.graph_digest(versions)
    profile = next((p for p in git_chain.reviewed_profiles() if p["digest"] == digest), None)
    paths = profile.pop("paths") if profile else {}
    if not steps and target["migration"] == start:
        if git_schema.graph_digest(previous) == digest:
            return [], None
        if profile and start == profile["head"]:
            return [], profile
        raise BackupError("同名修订的迁移历史发生变化，需核实目标结构")
    if not steps or steps[-1] != target["migration"]:
        raise BackupError("目标迁移路径与数据库起点不一致")
    if profile and paths.get(start) == steps:
        chain = [{"revision": r} for r in steps]
        chain[0]["previous"] = start
        return chain, profile
    before = {p.name: digest_file(p) for p in previous.glob("*.py")}
    after = {p.name: digest_file(p) for p in versions.glob("*.py")}
    if not before.items() <= after.items() or after.keys() - before.keys() != {
        s + ".py" for s in steps
    }:
        raise BackupError("历史迁移发生变化，当前维护工具缺少这条升级路径")
    result = []
    for revision in steps:
        name = revision + ".py"
        if not git_schema.valid_head(revision):
            raise BackupError("目标修订格式不受支持")
        step = git_chain.parse((versions / name).read_bytes(), name, {})
        if step["previous"] != start or step["revision"] != revision:
            raise BackupError("迁移分支尚未验证")
        result.append(step)
        start = revision
    return result, None


def check_web(directory: Path) -> None:
    manifest = json.loads((directory / MANIFEST).read_bytes())
    expected = manifest["dist_files"]
    if not expected.get("index.html") or any(
        file.is_symlink() or file.relative_to(directory).as_posix() not in expected
        for file in directory.rglob("*")
        if not file.is_dir() and file != directory / MANIFEST
    ):
        raise BackupError("目标网页文件与清单不一致")
    if any(
        Path(name).is_absolute()
        or ".." in Path(name).parts
        or digest_file(directory / name) != checksum
        for name, checksum in expected.items()
    ):
        raise BackupError("目标网页摘要不一致")


CHECK_SERVED = """
import hashlib, json, sys, urllib.request
from pathlib import Path
manifest = Path('/app/web/.ling-web-manifest.json').read_bytes()
if hashlib.sha256(manifest).hexdigest() != sys.argv[1]:
    raise ValueError("manifest changed")
client = urllib.request.build_opener(urllib.request.ProxyHandler({}))
for name, expected in json.loads(manifest)['dist_files'].items():
    url = 'http://127.0.0.1:6520/' + ('' if name == 'index.html' else name)
    with client.open(url, timeout=6) as response:
        if response.status != 200 or hashlib.sha256(response.read()).hexdigest()!=expected:
            raise ValueError("served asset")
"""


def check_served(stack: Stack, role: str, root: Path) -> None:
    stack.run(
        "exec",
        "-T",
        "--user",
        "10001:10001",
        role,
        "python",
        "-I",
        "-S",
        "-c",
        CHECK_SERVED,
        digest_file(root / "web" / MANIFEST),
        timeout=90,
    )


def candidate(
    directory: Path,
    old: dict,
    reference: str,
    commit: str,
    version: str,
    *,
    web: Path | None = None,
) -> tuple[dict, list, dict | None]:
    image = local_image_id(reference)
    if not image:
        raise BackupError("目标镜像尚未准备好")
    details = json.loads(
        offline(image, "python", "-I", "-B", "-c", PROBE, old["migration"]).strip().splitlines()[-1]
    )
    if (
        not protocol.is_full_commit(commit)
        or details["commit"] != commit
        or details["version"] != version
    ):
        raise BackupError("候选程序的版本或提交与确认目标不一致")
    public = directory / "web"
    if web:
        portable.archive_folder(web, directory / "web.tar")
        portable.unpack_folder(directory / "web.tar", public)
        (directory / "web.tar").unlink()
    else:
        materialize(image, "/app/web", public)
    check_web(public)
    previous = directory / "previous"
    versions = directory / "private" / "migrations" / "versions"
    materialize(old["app_image"], "/app/migrations/versions", previous)
    materialize(image, "/app/migrations/versions", versions)
    chain, graph = migration_plan(old["migration"], details, previous, versions)
    return {**details, "app_image": image, "reference": reference}, chain, graph


class PackageMigration:
    """Adapt the verified application material to the same dump, drill and transaction as Git."""

    def __init__(
        self,
        stack: Stack,
        directory: Path,
        old: dict,
        new: dict,
        chain: list,
        graph: dict | None,
        containers: dict,
    ):
        self.stack = stack
        self.root = directory / "private"
        self.source = self
        self.roles = layout.app_services(old["layout"])
        self.containers = containers
        self.chain = chain
        self.graph = graph
        self.shapes = {old["migration"]: old["guard"]["shape"]}
        self.next_commit = new["commit"]
        self.digest = git_schema.graph_digest(self.root / "migrations" / "versions")
        archive = directory / "backup"
        archive.mkdir(mode=0o700)
        self.config = dict(
            backup_dir=str(archive),
            project=old["project"],
            env_file=old["env"],
            requests=old["requests"],
            status=old["status"],
            compose_files=old["files"],
        )

    def path(self, revision: str) -> Path:
        self.verify(revision)
        return self.root

    def verify(self, revision: str) -> None:
        if (
            revision != self.next_commit
            or git_schema.graph_digest(self.root / "migrations" / "versions") != self.digest
        ):
            raise Refused("schema")

    def check_stopped(self) -> None:
        for name in self.roles:
            item = self._container(name)
            if item["State"]["Running"] or item["Id"] != self.containers[name]["Id"]:
                raise Refused("stopped")

    def _container(self, role: str) -> dict:
        name = self.roles[0] if role in ("api", "worker") and self.roles == ("app",) else role
        ids = self.stack.run("ps", "-a", "-q", name).split()
        if len(ids) != 1:
            raise Refused("runtime")
        return inspect_container(ids[0])

    def progress_address(self) -> None:
        return None


def image_env(before: bytes, reference: str) -> bytes:
    """Change the installed image in place in the dotenv text, retaining other settings."""
    output = []
    for line in before.decode().splitlines(keepends=True):
        if not re.match(r"^\s*(?:export\s+)?LING_APP_IMAGE\s*=", line):
            output.append(line)
    return ("".join(output).rstrip("\n") + "\nLING_APP_IMAGE=" + reference + "\n").encode()


def plan_configuration(stack: Stack, directory: Path, old: dict, option: dict) -> dict:
    env = stack.group.env_file
    image_mode = old["source"] == "image"
    reference = option["reference"] if image_mode else option["app_image"]
    overrides = {}
    for role in layout.app_services(old["layout"]):
        entry = {"image": reference}
        if image_mode:
            entry["environment"] = {"LING_APP_IMAGE": reference}
        elif role != "worker":
            entry["volumes"] = [f"{directory}/web:/app/web:ro"]
        overrides[role] = entry

    overlay = directory / "program.json"
    layout.atomic_config(overlay, {"services": overrides})
    before = env.read_bytes()
    write_private(directory / "before.env", before)
    candidate_env = directory / "target.env"
    write_private(candidate_env, image_env(before, reference) if image_mode else before)
    files = [p for p in old["files"] if p != old.get("program_overlay")]
    new = {**old, **option, "files": [*files, str(overlay)], "program_overlay": str(overlay)}
    launch = layout.target_stack(env, new).with_env(candidate_env).config()
    active = stack.config()
    for key, name in old["volumes"].items():
        if launch["volumes"][key]["name"] != name:
            raise BackupError("升级不能更换当前数据卷")
    for role in layout.app_services(old["layout"]):
        spec = launch["services"][role]
        previous = active["services"][role]
        if (
            spec["image"] != reference
            or spec["entrypoint"] != previous["entrypoint"]
            or spec.get("ports") != previous.get("ports")
            or spec.get("command") != previous.get("command")
        ):
            raise BackupError("升级不能改变启动方式或监听端口")
        for key in set(spec["environment"]) | set(previous["environment"]):
            if key != "LING_APP_IMAGE" and spec["environment"].get(key) != previous[
                "environment"
            ].get(key):
                raise BackupError("候选配置与当前环境不一致")
        if role != "worker" and spec["environment"].get("LING_RUN_MIGRATIONS") != "0":
            raise BackupError("候选应用必须由维护工具执行迁移")
        for m in spec["volumes"]:
            if m.get("target") == "/app/web" and not image_mode:
                if not m.get("read_only") or m.get("source") != str(directory / "web"):
                    raise BackupError("候选网页挂载不一致")
            elif m not in previous["volumes"]:
                raise BackupError("候选应用新增了未经确认的挂载")
    return new


def observed_guard(stack: Stack, record: dict) -> dict:
    db = stack.running(("db",))["db"]
    if db["Id"] != record["database"]:
        raise BackupError("数据库容器已变化，需先核对实际数据库")
    return database_guard(db["Id"], stack.migration(), False)


def verify_stage(
    stack: Stack, job: dict, root: Path, *, returning: bool = False
) -> tuple[dict, dict]:
    env = stack.group.env_file
    old = json.loads((root / "before.json").read_bytes())
    new = json.loads((root / "target.json").read_bytes())
    if job.get("target_guard"):
        new["guard"] = job["target_guard"]
    if (
        old["env"] != str(env)
        or old["project"] != stack.group.project
        or read_runtime(env, old["project"]) not in (old, new)
        or digest_file(env) not in (job["before_env"], job["target_env"])
        or (
            original_inputs(root, old) != job["original_inputs"]
            if returning and "original_inputs" in job
            else fingerprints(root, old, new) != job["inputs"]
        )
    ):
        raise BackupError("实例配置或升级材料已变化，请核对原任务")
    if not returning and local_image_id(new["reference"]) != new["app_image"]:
        raise BackupError("目标镜像内容发生变化")
    if not returning and new["source"] == "source":
        check_web(root / "web")
    return old, new


def original_inputs(root: Path, old: dict) -> str:
    # Never require a usable candidate or a readable new web directory to return.
    return inputs_digest(
        tuple(map(Path, old["files"]))
        + (
            root / "before.json",
            root / "target.json",
            root / "before.env",
        )
    )


def fingerprints(root: Path, old: dict, new: dict) -> str:
    return inputs_digest(
        tuple(map(Path, dict.fromkeys([*old["files"], *new["files"]])))
        + (
            root / "before.json",
            root / "target.json",
            root / "before.env",
            root / "target.env",
            root / "web" / MANIFEST,
        )
    )


def set_active(env: Path, root: Path, record: dict, name: str) -> None:
    content = (root / f"{name}.env").read_bytes()
    if env.read_bytes() != content:
        write_private(root / "publish.env", content)
        os.replace(root / "publish.env", env)
    protocol.atomic_write_json(runtime_file(env), record, mode=0o600)


def return_program(stack: Stack, journal: Journal) -> dict:
    """Only safe before any target write and with the original database."""
    job = journal.record
    if job["opened"]:
        raise BackupError("目标应用可能已接单，请保留现有数据并继续原任务")
    root = Path(job["directory"])
    old, new = verify_stage(stack, job, root, returning=True)
    if observed_guard(stack, old) != old["guard"]:
        raise BackupError("数据库已改变，不能重新开放原程序")
    journal.save("returning")
    env = stack.group.env_file
    layout.layout_permit(new, "closed")
    source = layout.target_stack(env, old)
    roles = layout.app_services(old["layout"])
    # A candidate may already exist but cannot have written. Stop it before
    # restoring the old permit, even when the two builds share a commit.
    for name in roles:
        for cid in source.run("ps", "-a", "-q", name).split():
            live = inspect_container(cid)
            if live["Id"] != job["containers"][name]:
                if (
                    live["Image"] != new["app_image"]
                    or live["Config"]["Labels"].get("local.ling.generation") != new["generation"]
                ):
                    raise BackupError("业务容器并非该任务的候选版本")
                docker("stop", "--timeout", "75", live["Id"], timeout=90)
    set_active(env, root, old, "before")
    expected = source.config()["services"]
    if any(local_image_id(expected[name]["image"]) != old["app_image"] for name in roles):
        raise BackupError("原镜像引用已改变，请核对固定镜像")
    layout.layout_permit(old, "open")
    layout.start_services(source, *roles)
    verify_deployment(source, old, roles[0])
    wait_for(lambda: layout.require_roles(source, old), "原业务启动未确认")
    journal.finish("returned")
    return {"phase": "returned", "id": job["id"], "commit": old["commit"]}


def activate(stack: Stack, journal: Journal) -> dict:
    job = journal.record
    root = Path(job["directory"])
    old, new = verify_stage(stack, job, root)
    env = stack.group.env_file
    target = layout.target_stack(env, new)
    roles = layout.app_services(old["layout"])
    guard = job.get("target_guard", new["guard"])
    new["guard"] = guard
    if observed_guard(stack, old) != guard:
        raise BackupError("实际数据库与已验证目标不一致，保留原任务")
    if not job["opened"]:
        journal.save("checking")
        layout.layout_permit(new, "check")
        set_active(env, root, new, "target")
        layout.start_services(target, *roles, force=True)
        wait_for(lambda: layout.checked(target, new), "候选版本未通过启动预检", seconds=60)
        layout.check_database(target, new)
        journal.save("opening", opened=True)
    else:
        if digest_file(env) != job["target_env"] or read_runtime(env, old["project"]) != new:
            raise BackupError("已开放的应用配置发生变化，请保留当前数据")
    layout.layout_permit(new, "open")
    if len(target.run("ps", "-q", *roles).split()) != len(roles):
        layout.start_services(target, *roles)
    verify_deployment(target, new, roles[0])
    check_served(target, roles[0], root)
    wait_for(lambda: layout.require_roles(target, new), "更新后后台进程尚未启动")
    verify_rollback_target(target, target.deployed())
    layout.check_database(target, new)
    journal.finish()
    return {k: job[k] for k in ("id", "phase", "target", "migration", "steps")}


def resume(stack: Stack, task_id: str) -> dict:
    with stack.locked():
        journal = Journal(stack.group.env_file)
        job = journal.resume(stack.group.project, "upgrade", task_id)
        old, _ = verify_stage(stack, job, Path(job["directory"]), returning=not job["opened"])
        if not job["opened"] and observed_guard(stack, old) == old["guard"]:
            return return_program(stack, journal)
        return activate(stack, journal)


def install(
    stack: Stack,
    original: dict,
    reference: str,
    commit: str,
    version: str,
    *,
    task_id: str | None = None,
    release: str | None = None,
    web: Path | None = None,
    recheck: Callable[[], None] | None = None,
    progress: Callable[[str, dict], None] | None = None,
    locked: bool = False,
) -> dict:
    env = stack.group.env_file
    task = task_id or uuid4().hex
    if not re.fullmatch(r"(?:upd_)?[0-9a-f]{32}", task):
        raise BackupError("升级任务编号无效")
    with nullcontext() if locked else stack.locked():
        journal = Journal(env)
        journal.require_idle()
        old = read_runtime(env, stack.group.project)
        if (
            original != old
            or old.get("source") not in ("source", "image")
            or not old.get("launcher")
        ):
            raise BackupError("请核对原部署的来源、配置与应用布局")
        stack = stack.effective()
        live = stack.deployed()
        verify_rollback_target(stack, live)
        if layout.inspect_layout(stack, live)["guard"] != old["guard"]:
            raise BackupError("实际数据库与原部署记录不同")
        roles = layout.app_services(old["layout"])
        if live[roles[0]]["Image"] != old["app_image"]:
            raise BackupError("运行镜像与原部署记录不同")
        if old["source"] == "image" and (
            not reference.startswith("ghcr.io/qsbb/ling-api@sha256:")
            or container_environment(live[roles[0]]).get("LING_APP_IMAGE") == reference
        ):
            raise BackupError("更新需要不同的固定镜像摘要")
        root = env.parent / ".ling-packages" / task
        root.mkdir(mode=0o700, parents=True)
        try:
            option, chain, graph = candidate(root, old, reference, commit, version, web=web)
            if old["source"] == "source":
                option["reference"] = option["app_image"]
                option["release_tag"] = release
            new = plan_configuration(stack, root, old, option)
            if graph and not chain:
                live_shape = json.loads(
                    git_backup._sql(old["database"], git_schema.project_facts(graph["tables"]))
                )["shape"]
                if live_shape not in (graph["shape"], graph.get("shape_with_btree_gist")):
                    raise BackupError("当前数据库与目标程序需要的结构不同")
            if recheck:
                recheck()
            layout.atomic_config(root / "before.json", old)
            layout.atomic_config(root / "target.json", new)
            for image in {old["app_image"], new["app_image"]}:
                docker("image", "tag", image, "ling-program:" + image.split(":", 1)[1])
            point = None
            if chain:
                adapter = PackageMigration(stack, root, old, new, chain, graph, live)
                point = git_backup.RecoveryPoint(
                    adapter,
                    old["commit"],
                    deployment_files=(root / "before.json", root / "program.json"),
                )
            if progress:
                progress("prepared", new)
            if (
                read_runtime(env, stack.group.project) != old
                or env.read_bytes() != (root / "before.env").read_bytes()
            ):
                raise BackupError("在线准备期间配置已改变")
            layout.check_database(stack, old)
            journal.begin(
                old["project"],
                "upgrade",
                task,
                directory=str(root),
                containers={name: live[name]["Id"] for name in roles},
                inputs=fingerprints(root, old, new),
                original_inputs=original_inputs(root, old),
                before_env=digest_file(root / "before.env"),
                target_env=digest_file(root / "target.env"),
                current=old["commit"],
                target=commit,
                source=old["source"],
                steps=option["steps"],
                migration=option["migration"],
            )
        except (Exception, KeyboardInterrupt):
            if not journal.inspect():
                shutil.rmtree(root, ignore_errors=True)
            raise
        try:
            journal.save("stopping")
            layout.layout_permit(old, "closed")
            stack.pause(live)
            if point:
                journal.save("backing_up")
                if progress:
                    progress("backup", new)
                point.save(task)
                journal.save("drilling")
                point.drill(task)
                expected = dict(
                    cluster=old["guard"]["cluster"], schema=new["migration"], shape=point.expected
                )
                journal.save("migrating", target_guard=expected)
                if progress:
                    progress("migrate", new)
                point.migrate(commit, old["guard"]["cluster"])
            if progress:
                progress("switch", new)
            return activate(stack, journal)
        except (Exception, KeyboardInterrupt):
            job = journal.record
            if job["opened"]:
                journal.save("held")
            elif observed_guard(stack, old) == old["guard"]:
                return_program(stack, journal)
            else:
                journal.save("held")
            raise
