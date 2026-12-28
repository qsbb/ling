"""Prepare content-addressed builders and runtimes without changing a live container."""

from __future__ import annotations

import ast
import json
import re
import subprocess
import tempfile
import tomllib
from pathlib import Path
from typing import TYPE_CHECKING, Any

from ling.updates import protocol

from .git_source import WEB, GitSource, Refused, run

if TYPE_CHECKING:
    from .git_runtime import ComposeRuntime

DEPLOY = Path(__file__).resolve().parents[1]
DIGEST = re.compile(r"sha256:[0-9a-f]{64}")
RUNTIME = {
    "pyproject.toml",
    "src/ling/__init__.py",
    "deploy/requirements.runtime.lock",
    "deploy/Dockerfile.api",
}
WEB_FILES = {WEB + "/package.json", WEB + "/pnpm-lock.yaml"}


def changes(source: GitSource, old: str, target: str, paths: set[str]) -> dict[str, Any]:
    flags: dict[str, Any] = {}
    if not paths.intersection(RUNTIME | WEB_FILES):
        return flags
    try:
        project = tomllib.loads(source.blob(target, "pyproject.toml").decode())
        version = project["project"]["version"]
        tree = ast.parse(source.blob(target, "src/ling/__init__.py"))
        declared = [
            ast.literal_eval(node.value)
            for node in tree.body
            if isinstance(node, ast.Assign)
            and any(isinstance(k, ast.Name) and k.id == "__version__" for k in node.targets)
        ]
        package = json.loads(source.blob(target, WEB + "/package.json"))
        if (
            not isinstance(version, str)
            or not re.fullmatch(r"\d+\.\d+\.\d+", version)
            or declared != [version]
            or package["version"] != version
            or project["project"]["name"] != "ling"
        ):
            raise Refused("version")
    except (ValueError, KeyError, TypeError, SyntaxError, AttributeError) as exc:
        raise Refused("version") from exc
    flags["target_version"] = version
    flags["runtime_changed"] = bool(paths & RUNTIME)
    flags["builder_changed"] = bool(paths & WEB_FILES)
    if paths & WEB_FILES == {WEB + "/package.json"}:
        before = json.loads(source.blob(old, WEB + "/package.json"))
        if isinstance(before, dict) and {**before, "version": version} == package:
            flags["builder_changed"] = False
    return flags


def record(source: GitSource, rev: str) -> dict[str, str]:
    file = source.root / (rev + ".environment.json")
    if not file.exists():
        return {}
    data = protocol.read_json_file(file)
    if (
        not data
        or data.get("commit") != rev
        or not all(DIGEST.fullmatch(data.get(k, "")) for k in ("image", "builder"))
    ):
        raise Refused("dependencies")
    return data


def _store(source: GitSource, rev: str, data: dict[str, str]) -> None:
    protocol.atomic_write_json(
        source.root / (rev + ".environment.json"), dict(data, commit=rev), mode=0o600
    )


def _build(recipe: Path, context: Path, *args: str) -> str:
    with tempfile.TemporaryDirectory() as temp:
        result = Path(temp) / "id"
        run(
            "docker",
            "build",
            "--iidfile",
            str(result),
            "-f",
            str(recipe),
            *args,
            str(context),
            timeout=2700,
        )
        image = result.read_text().strip()
        if not DIGEST.fullmatch(image):
            raise Refused("dependencies")
        return image


def _builder(source: GitSource, rev: str) -> str:
    # Only the two dependency inputs enter the install context.
    with tempfile.TemporaryDirectory(dir=source.root) as temp:
        for name in WEB_FILES:
            path = Path(temp) / name
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_bytes(source.blob(rev, name))
        return _build(DEPLOY / "update/Dockerfile.git-web", Path(temp))


def runtime_reference(config: dict, target: str) -> str:
    """A local image ID is never a registry digest and cannot be pulled."""
    images = config.get("runtime_images", {})
    if not isinstance(images, dict):
        raise Refused("runtime_reference")
    if target not in images:
        return ""
    pinned = images[target]
    if not isinstance(pinned, str):
        raise Refused("runtime_reference")
    if DIGEST.fullmatch(pinned):
        try:
            _inspect(pinned)
        except (OSError, ValueError, IndexError, KeyError, subprocess.SubprocessError) as exc:
            raise Refused("runtime_missing") from exc
    elif not re.fullmatch(r"[a-z0-9][a-z0-9.:-]*/[a-z0-9_./-]+@sha256:[0-9a-f]{64}", pinned):
        raise Refused("runtime_reference")
    return pinned


def _runtime(source: GitSource, target: str, version: str, pinned: str) -> str:
    if DIGEST.fullmatch(pinned):
        return pinned
    if pinned:
        inspect = ("docker", "image", "inspect", "--format", "{{.Id}}", pinned)
        try:
            return run(*inspect)
        except subprocess.CalledProcessError:
            run("docker", "pull", pinned, timeout=1800)
            return run(*inspect)
    with tempfile.TemporaryDirectory(dir=source.root) as tmp:
        recipe = Path(tmp) / "Dockerfile.api"
        recipe.write_text(runtime_recipe())
        return _build(
            recipe,
            source.path(target),
            "--build-arg",
            "LING_COMMIT=" + target,
            "--build-arg",
            "LING_VERSION=" + version,
        )


def runtime_recipe() -> str:
    # Supply the verified output in a scratch stage. The same downstream
    # Dockerfile verifies the manifest, installs the wheel and checks pip.
    recipe = (DEPLOY / "Dockerfile.api").read_text()
    start = "FROM --platform=$BUILDPLATFORM node:22-slim AS web"
    end = "FROM ${LING_PYTHON_BASE} AS runtime-dependencies"
    if (
        recipe.count(start) != 1
        or recipe.count(end) != 1
        or recipe.index(start) >= recipe.index(end)
    ):
        raise Refused("host_tool")
    return (
        recipe.partition(start)[0] + "FROM scratch AS web\n"
        "COPY web/ /web/dist/\n" + end + recipe.partition(end)[2]
    )


def _inspect(image: str) -> dict:
    if not DIGEST.fullmatch(image):
        raise Refused("dependencies")
    info = json.loads(run("docker", "image", "inspect", image))[0]
    if info["Id"] != image:
        raise Refused("dependencies")
    return info


def probe(rt: ComposeRuntime, rev: str, env: dict[str, str], base: str) -> None:
    image = env["image"]
    old = _inspect(base)
    spec = _inspect(image)
    labels = spec["Config"].get("Labels") or {}
    if (
        any(spec.get(k) != old.get(k) for k in ("Os", "Architecture", "Variant"))
        or spec["Config"]["User"] != old["Config"]["User"]
        or spec["Config"].get("Volumes") != old["Config"].get("Volumes")
        or labels.get("org.opencontainers.image.revision") != env["origin"]
        or labels.get("org.opencontainers.image.version") != env["version"]
    ):
        raise Refused("dependencies")
    version = run(
        "docker",
        "run",
        "--rm",
        "--pull",
        "never",
        "--network",
        "none",
        # 导入 API 时会校验数据库地址。试载不启动服务，也不读取部署凭据。
        "--env",
        "LING_DATABASE_URL=postgresql+asyncpg://db.invalid/ling_import_probe",
        "--read-only",
        "--security-opt",
        "no-new-privileges",
        "--cap-drop",
        "ALL",
        "--pids-limit",
        "128",
        "-v",
        f"{rt.source.path(rev)}:/app:ro",
        "--entrypoint",
        "python",
        image,
        "-B",
        "-c",
        """import sys,importlib.metadata as metadata
sys.path[:0]=["/app/src","/app"]
import ling,ling.app,ling.worker
if metadata.version("ling") != ling.__version__: raise RuntimeError()
print(ling.__version__)""",
    )
    if version != env["version"]:
        raise Refused("version")


def prepare(rt: ComposeRuntime, old: str, target: str, info: dict[str, Any]) -> None:
    source = rt.source
    requested = runtime_reference(rt.config, target) if info.get("runtime_changed") else ""
    active = record(source, old)
    saved = record(source, target)
    if not active:
        api, worker = (rt._container(role)["Image"] for role in ("api", "worker"))
        if api != worker or not DIGEST.fullmatch(api):
            raise Refused("dependencies")
        active = {"image": api, "builder": source.builder_identity()}
        _store(source, old, active)
    env = dict(saved or active)
    if info.get("builder_changed") and not saved:
        env["builder"] = _builder(source, target)
    source.builder = env["builder"]
    if source.builder_identity() != env["builder"]:
        raise Refused("web_dependencies")
    source.prepare(target, None if info["web_changed"] else old)
    if info.get("runtime_changed"):
        version = info["target_version"]
        if not saved:
            env.update(
                image=_runtime(source, target, version, requested),
                version=version,
                origin=target,
                reference=requested,
            )
        if (
            env.get("origin") != target
            or env.get("version") != version
            or env.get("reference") != requested
        ):
            raise Refused("dependencies")
    if env.get("origin"):
        probe(rt, target, env, active["image"])
    elif env["image"] != active["image"]:
        raise Refused("dependencies")
    if not saved:
        _store(source, target, env)
