"""Prepare one editable local copy and keep a read-only sharing handle on its source."""

from __future__ import annotations

import sys
from collections.abc import Iterator
from contextlib import contextmanager
from dataclasses import dataclass
from pathlib import Path

from connectors.desktop.computer_artifacts import ArtifactWitness
from connectors.desktop.computer_files import Selection
from ling.contracts import computer_use as c


def _path(label: str) -> Path:
    text = input(label).strip()
    if len(text) >= 2 and text[0] == text[-1] and text[0] in ("'", '"'):
        text = text[1:-1]
    return Path(text)


@dataclass(frozen=True, slots=True)
class Export:
    original: Path
    draft: Path
    output: Path
    fmt: c.OutputFormat
    project: Path | None = None
    base: int | None = None
    area: c.Crop | None = None

    @classmethod
    def ask(
        cls, fmt: c.OutputFormat, project: Path | None = None, base: int | None = None
    ) -> Export:
        print("请在本机指定三个不同的绝对路径。可将文件拖进终端。")
        original = _path("要保护的原件：")
        draft = _path("新建工作副本的位置：")
        output = _path(f"应用另存 {fmt.upper()} 的新位置：")
        if not project:
            folder = _path("本机版本库目录（可选，回车不留存）：")
            if folder != Path("."):
                project = folder
        area = None
        if fmt == "png":
            print(
                "若原件也是 PNG，可核对原尺寸、区域内有像素变化、区域外像素未改。坐标只在本机使用。"
            )
            line = input("原图左上角为 0 0。输入区域 x y 宽 高，空格分隔，回车跳过：").strip()
            if line:
                try:
                    x, y, width, height = map(int, line.split())
                    area = c.Crop(x=x, y=y, width=width, height=height)
                except ValueError:
                    raise ValueError("区域需要四个整数，位置非负，宽高为正") from None
        print("即将新建独立副本。本次共享期间原件只允许读取，退出伴生端后解除。")
        if project:
            print("版本库将立即明文保存起始原件，验收后另存导出版本。取消共享不会删除文件。")
        if input("输入 YES 准备副本，其他输入取消：").strip() != "YES":
            raise ValueError("已取消，未创建副本")
        return cls(original, draft, output, fmt, project, base, area)

    def selections(self) -> tuple[ArtifactWitness, Selection]:
        witness = ArtifactWitness(self.original, self.output, self.fmt, area=self.area)
        draft = Selection(self.draft)
        if draft.ref in {witness.source.ref, witness.target.ref} or draft.metadata() is not None:
            raise ValueError("原件、工作副本和导出不能重合，请为副本和导出选择新位置")
        if self.project and any(
            file.path.is_relative_to(self.project)
            for file in (witness.source, draft, witness.target)
        ):
            raise ValueError("请把原件、工作副本和导出放在本机版本库外")
        return witness, draft

    @contextmanager
    def prepare(self) -> Iterator[ArtifactWitness]:
        if sys.platform != "win32":
            raise ValueError("原件保护需要 Windows 本机文件共享模式")
        witness, draft = self.selections()
        # Selection.open uses FILE_SHARE_READ without write or delete sharing. Its
        # lifetime covers selection, reconnections and draining any native input.
        with witness.source.open() as (_, version):
            if version != witness.baseline:
                raise ValueError("原件已变化，未开始共享")
            if self.project:
                witness.track(self.project, self.base)
            witness.source.create_copy(draft, version)
            print("已新建并核对工作副本。请在应用中只打开副本，确认另存路径后再共享。")
            input("准备好后按回车选择窗口，Ctrl+C 退出并保留已建文件。")
            if not draft.metadata() or witness.target.metadata() is not None:
                raise ValueError("工作副本已移走或导出位置已被占用")
            yield witness
