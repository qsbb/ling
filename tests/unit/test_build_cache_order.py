"""检查 Dockerfile 中会让版本变更触发重装的指令顺序。"""

import re
import shlex
from pathlib import Path

import pytest

DEPLOY = Path(__file__).resolve().parents[2] / "deploy"


def _stage(path: Path, name: str | None = None) -> list[list[str]]:
    """按 FROM 分段，默认用最终阶段。只解析目标阶段，忽略注释并合并续行。"""
    lines = path.read_text(encoding="utf-8").splitlines()
    code = "\n".join(line.strip() for line in lines if not line.lstrip().startswith("#"))
    stages = re.split(r"(?im)^FROM\s+", code.replace("\\\n", " "))[1:]
    block = (
        stages[-1]
        if name is None
        else next(stage for stage in stages if stage.splitlines()[0].split()[-1] == name)
    )
    return [shlex.split(line, comments=True) for line in block.splitlines()[1:] if line]


def _check_wheel(stage: list[list[str]]) -> None:
    build = next(i for i, row in enumerate(stage) if row[:4] == ["RUN", "python", "-m", "build"])
    for filename in ("pyproject.toml", "README.md"):
        copies = [i for i, row in enumerate(stage) if row[0] == "COPY" and filename in row[1:-1]]
        assert copies and max(copies) < build
        for tool in ("build", "hatchling"):
            installs = [
                i
                for i, row in enumerate(stage)
                if row[:3] == ["RUN", "pip", "install"] and tool in row[3:]
            ]
            assert installs and max(installs) < min(copies), f"{tool} 安装依赖了 {filename}"


def _check_updater(stage: list[list[str]]) -> None:
    last_layer = max(i for i, row in enumerate(stage) if row[0] in {"COPY", "RUN"})
    for arg, label in (
        ("LING_COMMIT", "revision"),
        ("LING_VERSION", "version"),
        ("LING_SOURCE", "source"),
    ):
        args = [i for i, row in enumerate(stage) if row[0] == "ARG" and row[1].split("=")[0] == arg]
        binding = f"org.opencontainers.image.{label}=${{{arg}}}"
        labels = [i for i, row in enumerate(stage) if row[0] == "LABEL" and binding in row]
        assert args and min(args) > last_layer, f"{arg} 影响内容层缓存"
        assert labels and min(labels) > max(args), f"{label} 未绑定 {arg}"


def test_wheel_tools_precede_project_metadata() -> None:
    stage = _stage(DEPLOY / "Dockerfile.api", "app-wheel")
    _check_wheel(stage)
    with pytest.raises(AssertionError, match="README.md"):
        _check_wheel([["COPY", "README.md", "./"], *stage])


def test_updater_identity_follows_content_layers() -> None:
    stage = _stage(DEPLOY / "updater" / "Dockerfile")
    _check_updater(stage)
    with pytest.raises(AssertionError, match="LING_VERSION"):
        _check_updater([["ARG", "LING_VERSION=unknown"], *stage])
