"""Start the companion inside the signed-in Windows user's desktop."""

from __future__ import annotations

import argparse
import asyncio
import getpass
import hashlib
import ipaddress
import logging
import os
import sys
from contextlib import ExitStack
from pathlib import Path

import httpx

from connectors.desktop.companion import DesktopCompanion
from ling.ops.transport import transport_problem


class ManualSelectionError(ValueError):
    """A local error message with no observation payload."""


class CopyMismatch(ValueError):
    """The local copy did not match the requested checkpoint."""


async def _run(url: httpx.URL, token: str, review: list[str] | None = None) -> None:

    async with httpx.AsyncClient(
        base_url=url,
        headers={"Authorization": f"Bearer {token}"},
        follow_redirects=False,
        trust_env=False,
    ) as http:
        if review:
            from connectors.desktop.checkpoint import verify_copy

            if not await verify_copy(http, review[0], Path(review[1])):
                raise CopyMismatch
            print("已在这台设备核对相同版本；没有改写文件。")
            return
        from connectors.desktop.windows import WindowsNotepad

        await DesktopCompanion(http, WindowsNotepad()).run()


def computer_url(url: httpx.URL) -> str:
    if url.scheme == "http" and url.host != "localhost":
        try:
            local = ipaddress.ip_address(url.host).is_loopback
        except ValueError:
            local = False
        if not local:
            raise ValueError("远程共享窗口请使用 HTTPS")
    scheme = "wss" if url.scheme == "https" else "ws"
    return str(url.copy_with(scheme=scheme, path="/v1/desktop/companion/computer"))


def _require_interactive_desktop() -> None:
    from connectors.desktop.windows import WindowsNotepad

    try:
        if WindowsNotepad().ready():
            return
    except OSError:
        pass
    raise ManualSelectionError("请先进入未锁屏的 Windows 交互桌面")


def _computer(endpoint: str, token: str, args: argparse.Namespace) -> None:
    from connectors.desktop.computer import Journal, run
    from connectors.desktop.computer_surface import Unavailable
    from connectors.desktop.computer_windows import WindowsSurface

    with ExitStack() as lifetime:
        prepared = None
        if args.guided_export:
            from connectors.desktop.computer_export import Export

            _require_interactive_desktop()
            try:
                task = Export.ask(args.guided_export, args.project, args.base_version)
                prepared = lifetime.enter_context(task.prepare())
            except ValueError as exc:
                raise ManualSelectionError(str(exc)) from None
            except (EOFError, OSError):
                raise ManualSelectionError(
                    "未开始共享。请检查原件是否被占用、目录是否可用，副本与导出需使用新位置。"
                ) from None
        try:
            surface = WindowsSurface.select(
                args.computer,
                args.pixels,
                args.copy_target,
                args.application,
                original=args.original,
                verify_format=args.verify_format,
                project=None if prepared else args.project,
                base=None if prepared else args.base_version,
                prepared=prepared,
            )
        except ImportError:
            raise ManualSelectionError(
                '需要安装电脑控制依赖，请运行 py -m pip install ".[computer-use]"'
            ) from None
        except (Unavailable, ValueError, EOFError, OSError):
            raise ManualSelectionError("未开始共享，请检查交互桌面、窗口选择和输出位置") from None
        root = Path(os.environ.get("LOCALAPPDATA") or Path.home()) / "Ling" / "computer"
        namespace = hashlib.sha256((endpoint + "\n" + token).encode()).hexdigest()
        asyncio.run(run(endpoint, token, surface, Journal(root / namespace / "receipts.sqlite3")))


def _local_version(args: argparse.Namespace) -> None:
    from connectors.desktop.computer_files import Selection
    from connectors.desktop.computer_versions import KINDS, Project

    if any(
        (
            args.url,
            args.computer,
            args.verify_copy,
            args.application,
            args.pixels,
            args.verify_format,
            args.copy_target,
        )
    ):
        raise ValueError("请单独运行本机版本命令")
    source = Selection(args.original) if args.original else None
    output = Selection(args.prepare_copy) if args.prepare_copy else None
    if output and output.metadata() is not None:
        raise FileExistsError("目标已存在")
    base = args.base_version
    if args.list_versions:
        if source or output or base is not None or not args.project:
            raise ValueError("请仅指定项目")
        head, versions = Project(args.project).list_versions()
        for item in versions:
            label = "当前" if head == item.number else "另存" if item.separate else "历史"
            print(
                f"v{item.number} · {label} · {KINDS[item.kind]} · {item.size} 字节 · "
                f"{item.created} · 核对起点 {item.base or '无'}"
            )
        return
    if args.restore_version is not None:
        if not args.project or source or not output or base is not None:
            raise ValueError("恢复版本需要新副本")
        Project(args.project).restore(args.restore_version, output)
        print(f"已将 v{args.restore_version} 恢复为独立副本，项目当前版本未改变。")
        return
    if not source:
        raise ValueError("需要本机原件")
    if args.compare_version is not None:
        if not args.project or output or base is not None:
            raise ValueError("核对版本只读取一份原件")
        state = Project(args.project).compare(args.compare_version, source)
        print(
            {
                "same": "内容、文件身份与修改时间都与所选版本相符。",
                "same_content": "内容相同，文件身份或修改时间不同。再次使用时请显式选择起始版。",
                "changed": "内容与所选版本不同，无法判定修改者。",
            }[state]
        )
        return
    if args.record_change:
        if not args.project or output or base is None:
            raise ValueError("登记变化需要版本库与明确起点")
        number, separate = Project(args.project).record_change(base, source)
        result = "当前版本已变化，新内容单独保留。" if separate else "已将其设为本机当前版本。"
        print(f"已登记本机版本 v{number}，修改者未知。{result}")
        return
    if not output or (base is not None and not args.project):
        raise ValueError("请指定独立工作副本")
    start = source.snapshot()
    if args.project:
        project = Project(args.project, create=base is None)
        project.outside(output)
        number = project.start(source, start, base=base)
        print(f"已核对本机起始版 v{number}。版本库在本机明文保存，请妥善保管。")
    source.create_copy(output, start)
    print("已新建并核对独立工作副本。请在应用中只打开副本进行编辑。")


def main() -> int:
    parser = argparse.ArgumentParser(description="Ling 的 Windows 桌面伴生端")
    parser.add_argument("--url", help="Ling API 地址，如 https://ling.example")
    parser.add_argument(
        "--verify-copy",
        nargs=2,
        metavar=("ACTIVITY", "LOCAL_FILE"),
        help="只读核对另一台设备的作品断点",
    )
    parser.add_argument(
        "--computer",
        choices=["field", "window", "desktop"],
        help="在本机选定编辑区、窗口或专用桌面",
    )
    parser.add_argument(
        "--pixels", action="store_true", help="允许为所选窗口申请画面读取与坐标操作"
    )
    parser.add_argument("--copy-target", type=Path, help="用于核实副本的新文件绝对路径")
    parser.add_argument("--original", type=Path, help="只读核对的本机原件路径")
    parser.add_argument(
        "--guided-export",
        choices=["png", "json", "text"],
        help="在 Windows 本机准备独立工作副本，保护原件并核对导出",
    )
    parser.add_argument(
        "--verify-format", choices=["png", "json", "text"], help="同时核对新文件格式和原件版本"
    )
    parser.add_argument(
        "--prepare-copy", type=Path, help="仅从 --original 新建本机工作副本，不连接服务"
    )
    parser.add_argument(
        "--application",
        action="append",
        type=Path,
        default=[],
        help="专用桌面中允许启动的应用绝对路径，可重复",
    )
    parser.add_argument("--project", type=Path, help="可选。本机明文保留原件和验收版的独立目录")
    parser.add_argument("--base-version", type=int, help="明确选用的本机起始版本号")
    versions = parser.add_mutually_exclusive_group()
    versions.add_argument("--list-versions", action="store_true", help="仅列出本机项目的已有版本")
    versions.add_argument(
        "--restore-version", type=int, help="恢复指定版本到 --prepare-copy 新位置"
    )
    versions.add_argument("--compare-version", type=int, help="将 --original 与指定版本作只读比较")
    versions.add_argument(
        "--record-change", action="store_true", help="以 --base-version 为核对起点登记本机另选原件"
    )
    args = parser.parse_args()
    if args.guided_export and (
        args.computer not in {"window", "desktop"}
        or args.original
        or args.prepare_copy
        or args.copy_target
        or args.verify_format
        or args.list_versions
        or args.record_change
        or args.restore_version is not None
        or args.compare_version is not None
        or args.verify_copy
    ):
        parser.error("副本引导仅适用于窗口或专用桌面。请在引导中指定文件，不要混用本机版本命令")
    if (
        args.prepare_copy
        or args.list_versions
        or args.record_change
        or args.restore_version is not None
        or args.compare_version is not None
    ):
        try:
            _local_version(args)
        except (ValueError, OSError) as exc:
            parser.error(
                f"本机操作未完成。{exc}"
                if isinstance(exc, ValueError)
                else "请检查原件、目录和输出位置。不会覆盖既有文件。"
            )
        return 0
    if args.base_version is not None and not args.project:
        parser.error("选择起始版本时需要 --project")
    if (
        args.project
        and not args.guided_export
        and not (args.computer and args.original and args.copy_target and args.verify_format)
    ):
        parser.error("使用版本库时请同时启用原件和导出格式核对")
    if not args.url:
        parser.error("请提供 --url")
    if (args.original or args.verify_format) and not (
        args.original and args.verify_format and args.copy_target
    ):
        parser.error("成果核对需要同时指定 --original、--copy-target 和 --verify-format")
    if args.computer and args.verify_copy:
        parser.error("核对作品断点与共享电脑需分别启动")
    if (args.pixels or args.copy_target) and args.computer not in {"window", "desktop"}:
        parser.error("画面和副本核实仅适用于窗口或专用桌面")
    if args.application and args.computer != "desktop":
        parser.error("指定应用只适用于专用桌面")
    if sys.platform != "win32" and not args.verify_copy:
        parser.error("请在已登录的 Windows 桌面中启动伴生端")
    try:
        url = httpx.URL(args.url)
    except httpx.InvalidURL:
        parser.error("Ling 地址无效")
    if (
        url.scheme not in {"http", "https"}
        or not url.host
        or url.userinfo
        or url.path not in {"", "/"}
        or url.query
        or url.fragment
    ):
        parser.error("请输入 Ling 实例的 HTTP 或 HTTPS 根地址")
    try:
        endpoint = computer_url(url) if args.computer else ""
        if endpoint:
            _require_interactive_desktop()
    except ValueError as exc:
        parser.error(str(exc))
    token = os.environ.get("LING_DESKTOP_TOKEN") or getpass.getpass("配对令牌：")
    if len(token) != 43 or not token.isascii() or any(char.isspace() for char in token):
        parser.error("请提供 Ling 生成的 Windows 配对令牌")
    logging.basicConfig(level=logging.INFO, format="%(levelname)s %(message)s")
    logging.getLogger("httpx").setLevel(logging.WARNING)
    logging.getLogger(__name__).info("正在连接 Ling，按 Ctrl+C 可退出")
    try:
        if endpoint:
            try:
                _computer(endpoint, token, args)
            except ManualSelectionError as exc:
                print(str(exc), file=sys.stderr)
                return 1
            except (ValueError, ConnectionRefusedError):
                print("本次共享中断，请检查配对、伴生端和服务版本", file=sys.stderr)
                return 1
        else:
            asyncio.run(_run(url, token, args.verify_copy))
    except KeyboardInterrupt:
        return 0
    except CopyMismatch:
        print("无法核对作品断点，请确认所选文件可读且名称和内容与该版本一致。", file=sys.stderr)
    except (httpx.HTTPError, OSError, ValueError, KeyError, TypeError) as exc:
        if isinstance(exc, httpx.HTTPStatusError) and exc.response.status_code == 401:
            print("配对已失效。请核对 Ling 地址和令牌。", file=sys.stderr)
        else:
            print(f"伴生端操作失败，{transport_problem(exc)}。", file=sys.stderr)
    else:
        return 0
    return 1


if __name__ == "__main__":
    raise SystemExit(main())
