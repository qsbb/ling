"""Ling 单机维护。默认只查看状态，使用已有项目和数据库。"""

from __future__ import annotations

import argparse
import json
import os
import subprocess
import sys
import tarfile
import time
import tomllib
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
sys.path[:0] = [str(ROOT), str(ROOT / "src")]

from deploy.backup import restore_full as backup  # noqa: E402
from deploy.cli import ling as installer  # noqa: E402
from deploy.maintenance import layout, operations, repair  # noqa: E402
from deploy.maintenance.installation import read_runtime  # noqa: E402
from deploy.maintenance.journal import Journal  # noqa: E402
from deploy.update.git_source import Refused  # noqa: E402

from ling.backup_restore import SUFFIX, BackupError  # noqa: E402
from ling.updates import git_channel, protocol  # noqa: E402


def instance(args: argparse.Namespace) -> backup.Stack:
    folder = Path(args.dir or ".").expanduser().resolve()
    record = protocol.read_json_file(folder / ".ling-runtime.json") or {}
    if (
        not args.env_file
        and not record
        and not (folder / ".env").exists()
        and (folder / "deploy" / ".env").is_file()
    ):
        folder = folder / "deploy"
        record = protocol.read_json_file(folder / ".ling-runtime.json") or {}
    original = protocol.read_json_file(folder / "install-state.json", max_bytes=1024 * 1024) or {}
    registered = original.get("layout") or {}
    git = tomllib.loads(args.git_config.read_text()) if args.git_config else {}
    env = (
        Path(
            args.env_file
            or git.get("env_file")
            or record.get("env")
            or registered.get("env_file")
            or folder / ".env"
        )
        .expanduser()
        .resolve()
    )
    record = protocol.read_json_file(env.parent / ".ling-runtime.json") or record
    project = (
        args.project
        or git.get("project")
        or record.get("project")
        or original.get("project")
        or "ling"
    )
    active = read_runtime(env, project)
    configured = (
        active.get("files")
        or args.compose_file
        or git.get("compose_files")
        or registered.get("compose", {}).get("files")
    )
    if not configured:
        name = "compose.yaml" if env.is_file() and not original else "compose.image.yaml"
        configured = [folder / name if (folder / name).exists() else ROOT / "deploy" / name]
    files = tuple(Path(f).expanduser().resolve() for f in configured)
    return backup.Stack(installer.ComposeGroup(project, files, env))


def git_upgrade(record: dict, confirm: str | None) -> dict:
    status = Path(record["status"])
    requests = Path(record["requests"])
    private = Path(record["git_root"])

    def snapshot():
        current = protocol.read_json_file(private / "deployment.json") or {}
        return git_channel.status_view(
            status, requests, current.get("current"), current.get("manifest")
        )

    view = snapshot()
    if not view["online"]:
        raise BackupError("Git 维护程序不在线，请先查看 ling status")
    if view["busy"]:
        if view["queued"]:
            return {
                "id": operations.queued_git_task(record) or view["generation"],
                "state": "queued",
                "queued": True,
            }
        return {
            "id": view.get("task_id") or view.get("generation"),
            "state": view["state"],
            "queued": False,
        }
    if confirm:
        if confirm != (view["plan_id"] or view["generation"]) or not (
            view["can_apply"] or view["can_upgrade"]
        ):
            raise BackupError("已确认的计划与当前目标或影响不一致，请重新检查")
        action = "upgrade" if view["can_upgrade"] else "apply"
    else:
        if not view["can_check"]:
            raise BackupError("请先核对当前程序或未完成的升级任务")
        action = "check"
    generation = view["generation"]
    git_channel.submit(
        requests,
        dict(
            action=action,
            target=None if action == "check" else view["target"],
            current=view["current"],
            generation=generation,
        ),
    )
    if action != "check":
        return {"id": generation, "action": action, "target": view["target"], "state": "queued"}
    until = time.monotonic() + 30
    while time.monotonic() < until:
        view = snapshot()
        if not view["busy"] and view.get("generation") != generation:
            break
        time.sleep(0.5)
    else:
        state = "checking" if view["busy"] else "unknown"
        return {
            "id": generation,
            "state": "queued" if view.get("queued") else state,
            "message": "暂未收到本次检查的结果，请用 ling status 核对原任务。",
        }
    result = {
        k: view[k]
        for k in (
            "state",
            "current",
            "target",
            "target_version",
            "unchanged",
            "web_changed",
            "runtime_changed",
            "release_summary",
            "migration_steps",
            "effects",
            "blockers",
            "message",
        )
    }
    if view["unchanged"]:
        result["message"] = "运行内容没有变化，保留当前提交，无需重启。"
    if view["can_apply"] or view["can_upgrade"]:
        result.update(
            confirm=view["plan_id"] or view["generation"],
            impact="暂停收发后备份和预演，再迁移数据库并切换程序，启用后不能直接退回旧版"
            if view["can_upgrade"]
            else "短暂停写并切换程序，数据库不重启",
        )
    return result


def git_repair(stack: backup.Stack, record: dict, task_id: str, target: str | None) -> dict:
    from deploy.maintenance.service import healthy

    env = stack.group.env_file
    with stack.locked():
        if read_runtime(env, stack.group.project) != record or not record.get("git_config"):
            raise BackupError("未找到原 Git 任务的维护程序")
        if not healthy(env, record["generation"]):
            raise BackupError("请先用 ling repair 恢复维护容器")
        root = Path(record["git_root"])
        job = protocol.read_json_file(root / "transition.json") or {}
        if (
            job.get("phase") != "held"
            or job.get("task") != task_id
            or not protocol.is_request_id(task_id)
        ):
            raise BackupError("指定编号与暂停的 Git 更新不一致")
        if target and not protocol.is_full_commit(target):
            raise BackupError("更换修复版本需要同来源的完整提交号")
        path = root / "resume-request.json"
        request = dict(task=task_id, previous=job["target"], target=target or job["target"])
        if path.exists() and protocol.read_json_file(path) != request:
            raise BackupError("已有待处理的修复选择，请先核对原任务")
        if not path.exists():
            protocol.atomic_write_json(path, request, mode=0o600)
        return {"phase": "queued", **request}


def run(args: argparse.Namespace) -> dict | None:
    stack = instance(args)
    env = stack.group.env_file
    record = read_runtime(env, stack.group.project)
    action = args.action
    if action == "doctor":
        return operations.diagnose(stack)
    if action == "status":
        result = operations.observe(stack)
        if args.json:
            return result
        operations.print_status(result)
        return None
    if action == "logs":
        operations.logs(stack, args.tail, args.follow, args.service)
        return None
    if action in ("restart", "start", "stop"):
        return operations.lifecycle(
            stack, action, worker_only=getattr(args, "role", None) == "worker"
        )
    if action == "repair":
        return repair.repair(stack, args.maintainer_image)
    if action == "layout":
        return layout.switch_layout(
            stack,
            args.layout,
            maintainer=args.maintainer_image,
            git_path=args.git_config.resolve() if args.git_config else None,
        )
    if action == "resume":
        task = Journal(env).inspect()
        if not task and record.get("git_config"):
            return git_repair(stack, record, args.id, args.retarget)
        if args.retarget:
            raise BackupError("只有已暂停的 Git 升级可以选择修复版本")
        if task.get("action") == "upgrade":
            from deploy.maintenance import program

            return program.resume(stack, args.id)
        if task.get("action") == "layout":
            return layout.resume_layout(stack, args.id)
        if task.get("action") in ("start", "stop", "restart"):
            return operations.lifecycle(stack, task["action"], resume=args.id)
        return backup.resume_maintenance(stack, args.id, reviewed_gap=args.reviewed_gap)
    if action == "snapshot":
        if not args.file.name.endswith(SUFFIX):
            raise BackupError(f"备份文件应以 {SUFFIX} 结尾")
        return backup.create_snapshot(stack, args.file)
    if action == "restore":
        return backup.restore_snapshot(stack, args.file, port=args.port)
    if action == "upgrade":
        if args.find_repair:
            from deploy.maintenance.service import build_git

            if not record.get("git_config"):
                raise BackupError("此实例未接入 Git 更新")
            executor = build_git(stack, record)
            executor.find_repair()
            return None
        journal = Journal(env)
        active = journal.inspect()
        if active.get("action") == "upgrade":
            return dict(
                state="existing",
                **{k: active.get(k) for k in ("id", "phase", "target", "updated_at")},
            )
        journal.require_idle()
        if record.get("source") == "source" or args.source_current:
            from deploy.maintenance import source

            return source.upgrade(
                stack,
                record,
                args.confirm,
                checkout=args.source_current,
                prebuilt=args.prebuilt_web,
            )
        if record.get("git_config"):
            return git_upgrade(record, args.confirm)
        if record.get("source") == "image" and record.get("maintainer"):
            from deploy.maintenance import images

            return images.upgrade(stack, record, args.confirm)
        raise BackupError("未找到该实例的更新程序，请核对原安装来源和更新配置")
    raise BackupError("未知命令")


def parse(argv: list[str]) -> argparse.Namespace:
    common = argparse.ArgumentParser(add_help=False)
    common.add_argument("--dir", help="安装目录")
    common.add_argument("--env-file", help="环境文件")
    common.add_argument("-f", "--compose-file", action="append", help="按部署顺序重复指定")
    common.add_argument("--project", help="Compose 项目")
    common.add_argument("--git-config", type=Path, help="接管原 Git 更新器的 TOML 配置")
    common.add_argument("--json", action="store_true")
    # -f is follow for logs. Use the full --compose-file option with that command.
    if "logs" in argv:
        position = argv.index("logs")
        argv = [
            "--follow" if index > position and arg == "-f" else arg
            for index, arg in enumerate(argv)
        ]
    options, rest = common.parse_known_args(argv)
    parser = argparse.ArgumentParser(
        prog="ling",
        description=__doc__,
        parents=[common],
        epilog="日常备份和演练保留原参数。用 ling backup --help 和 ling restore-drill --help 查看。"
        "旧镜像实例登记见 ling adopt --help。",
    )
    commands = parser.add_subparsers(dest="action", required=True)
    commands.add_parser("install", help="安装镜像或源码，指定 --maintainer-image 后切换为三容器")
    commands.add_parser("status", help="服务、进程、队列和原任务")
    commands.add_parser("doctor", help="核对部署与运行情况")
    logs = commands.add_parser("logs", help="合看 API 和 Worker 结构化事件")
    logs.add_argument("--follow", action="store_true")
    logs.add_argument("--tail", type=int, default=80)
    logs.add_argument(
        "--service", choices=["api", "worker", "db"], help="按进程筛选，db 显示数据库容器日志"
    )
    commands.add_parser("restart", help="只重启应用，附 worker 只重启后台").add_argument(
        "role", nargs="?", choices=["worker"]
    )
    commands.add_parser("stop", help="停止业务和数据库，保留维护入口")
    commands.add_parser("start", help="启动原数据库和应用")
    upgrade = commands.add_parser("upgrade", help="先检查计划，使用 --confirm 计划编号提交")
    choice = upgrade.add_mutually_exclusive_group()
    choice.add_argument("--confirm")
    choice.add_argument("--source-current", type=Path, help="从指定的原源码检出构建并安装当前提交")
    upgrade.add_argument(
        "--prebuilt-web", action="store_true", help="验证并使用源码安装的预构建网页"
    )
    choice.add_argument("--find-repair", action="store_true", help="查询已暂停任务的同源修复版本")
    switch = commands.add_parser("layout", help="同版本切换布局，维护容器将获得本机 Docker 权限")
    switch.add_argument("layout", choices=["split", "combined"])
    switch.add_argument(
        "--maintainer-image", default="", help="首次接管时指定已在本机的可信维护镜像"
    )
    commands.add_parser("repair", help="单独修复或更新维护容器").add_argument("--maintainer-image")
    commands.add_parser("snapshot", help="创建可移机整包").add_argument("file", type=Path)
    restore = commands.add_parser("restore", help="恢复至新卷")
    restore.add_argument("file", type=Path)
    restore.add_argument("--port", help="新机端口")
    resume = commands.add_parser("resume", help="继续原任务")
    resume.add_argument("id")
    resume.add_argument("--retarget", help="暂停的 Git 更新可指定同来源的修复提交，沿用现有数据")
    resume.add_argument(
        "--reviewed-gap",
        action="store_true",
        help="空机恢复时确认已核对数据截止后的遗忘、授权和外发回执，允许开放业务",
    )
    result = parser.parse_args(rest or ["status"], namespace=options)
    if getattr(result, "prebuilt_web", False) and not result.source_current:
        parser.error("--prebuilt-web 仅适用于 --source-current")
    return result


def install(argv: list[str]) -> int:
    """Finish the normal first installation before changing the process layout."""
    special = argparse.ArgumentParser(prog="ling install", add_help=False, allow_abbrev=False)
    special.add_argument(
        "--maintainer-image", default="", help="切换三容器并授予维护容器 Docker 权限"
    )
    special.add_argument("--source", action="store_true", help="安装本机源码检出，默认安装发布镜像")
    flags, original = special.parse_known_args(argv[1:])
    help_only = "-h" in original or "--help" in original
    if help_only and not flags.source:
        special.print_help()
        return installer.main(["install", "--help"])
    if not flags.source and not flags.maintainer_image:
        return installer.main(argv)
    image = (
        layout.checked_image(flags.maintainer_image)
        if flags.maintainer_image and not help_only
        else ""
    )
    if flags.source:
        parser = argparse.ArgumentParser(prog="ling install", parents=[special], allow_abbrev=False)
        parser.add_argument("--dir", type=Path, default=ROOT)
        parser.add_argument("--project")
        parser.add_argument("--admin-user")
        parser.add_argument("--port")
        parser.add_argument("--python-base")
        parser.add_argument("--prebuilt-web", action="store_true")
        parser.add_argument(
            "--enable-updates", action="store_true", help="同意通过维护容器安装官方源码稳定版"
        )
        source = parser.parse_args(original)
        if source.enable_updates and not image:
            raise BackupError("启用网页更新需指定维护镜像")
        root = source.dir.expanduser().resolve()
        env = root / "deploy/.env"
        if not (root / "deploy/install.sh").is_file() or env.exists():
            raise BackupError("请指定未安装的源码检出，已有部署请用 ling upgrade 或 ling layout")
        args = ["bash", "deploy/install.sh"]
        for name in ("project", "admin_user", "port", "python_base"):
            if value := getattr(source, name):
                args.extend(["--" + name.replace("_", "-"), value])
        if source.prebuilt_web:
            args.append("--prebuilt-web")
        # The first API container goes away when switching the layout.
        # Store its temporary password in the protected installation file.
        settings = dict(os.environ)
        if image:
            settings["LING_INSTALL_MANAGED"] = "1"
        result = subprocess.call(args, cwd=root, env=settings)
        if result or not image:
            return result
        enable = source.enable_updates
        folder = env.parent
    else:
        options = installer.resolve_install_options(
            installer.build_parser().parse_args(["install", *original]), managed=True
        )
        initial = installer.Installer(options)
        result = initial.run()
        if result or initial.state.get("status") != "complete":
            return result
        folder = options.dir
        enable = False
    stack = instance(parse(["--dir", str(folder), "status"]))
    result = layout.switch_layout(stack, "combined", maintainer=image, enable_source_updates=enable)
    print(json.dumps(result, ensure_ascii=False, indent=2))
    return 0


def main(argv: list[str]) -> int:
    if argv and argv[0] in ("backup", "restore-drill", "adopt"):
        return installer.main(argv)
    args = None
    try:
        if argv and argv[0] == "install":
            return install(argv)
        args = parse(argv)
        if result := run(args):
            if args.action == "doctor":
                if args.json:
                    print(json.dumps(result, ensure_ascii=False, indent=2))
                else:
                    operations.print_status(result)
                return 0 if result["verified"] else 1
            print(json.dumps(result, ensure_ascii=False, indent=2))
        return 0
    except installer.LingError as exc:
        if args is not None and exc.exit_code == installer.EXIT_LOCK:
            try:
                stack = instance(args)
                Journal(stack.group.env_file).require_idle()
                if task := operations.local_status(stack)["active"]:
                    print(
                        f"已有维护任务 {task['id']}（{task['action']}，{task['phase']}），请用 ling status 查看进度",
                        file=sys.stderr,
                    )
                    return exc.exit_code
            except ValueError as busy:
                print(str(busy), file=sys.stderr)
                return exc.exit_code
        print(exc.message, file=sys.stderr)
        return exc.exit_code
    except (
        BackupError,
        ValueError,
        Refused,
        OSError,
        subprocess.SubprocessError,
        protocol.ProtocolError,
        tarfile.TarError,
    ) as exc:
        print(f"维护未完成。{exc}", file=sys.stderr)
        return 1
    except KeyboardInterrupt:
        return 130


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))
