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


def _computer(endpoint: str, token: str, args: argparse.Namespace) -> None:
    from connectors.desktop.computer import Journal, run
    from connectors.desktop.computer_surface import Unavailable
    from connectors.desktop.computer_windows import WindowsSurface

    try:
        surface = WindowsSurface.select(
            args.computer,
            args.pixels,
            args.copy_target,
            args.application,
            original=args.original,
            verify_format=args.verify_format,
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
    args = parser.parse_args()
    if args.prepare_copy:
        if not args.original or any(
            (
                args.verify_copy,
                args.computer,
                args.application,
                args.pixels,
                args.verify_format,
                args.copy_target,
                args.url,
            )
        ):
            parser.error("准备工作副本只需 --original 和 --prepare-copy")
        from connectors.desktop.computer_files import Selection

        try:
            source = Selection(args.original)
            source.create_copy(Selection(args.prepare_copy), source.snapshot())
        except (ValueError, OSError):
            parser.error("未能确认独立副本。请检查本机原件和输出位置，不要使用未核实的文件。")
        print("已新建并核对独立工作副本。请在应用中只打开副本进行编辑。")
        return 0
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
