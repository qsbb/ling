"""Exercise Git snapshot preparation and the real Docker import gate without service data."""

from __future__ import annotations

import argparse
import tarfile
import tempfile
import tomllib
from pathlib import Path
from types import SimpleNamespace

from deploy.update import git_environment as env
from deploy.update.git_source import INPUTS, GitSource, run, verify


def from_image(source: GitSource, sha: str, image: str) -> None:
    """Use the exact image assets and only the committed snapshot, never the checkout."""
    if not env.DIGEST.fullmatch(image):
        raise ValueError("expected an immutable image ID")
    root = source.path(sha)
    root.mkdir()
    tar = source.root / "source.tar"
    source.git("archive", "--output", str(tar), sha, "--", *INPUTS)
    with tarfile.open(tar) as archive:
        for entry in archive:
            if not (entry.isfile() or entry.isdir()):
                raise ValueError("unexpected entry")
            archive.extract(entry, root, filter="data")
    (root / ".revision").write_text(sha + "\n")
    container = run("docker", "create", "--pull", "never", "--network", "none", image)
    try:
        run("docker", "cp", container + ":/app/web", str(root / "web"))
    finally:
        run("docker", "rm", "-v", container)
    verify(root)


def check(repo: Path, image: str | None) -> None:
    sha = run("git", "-C", str(repo), "rev-parse", "HEAD")
    with tempfile.TemporaryDirectory() as tmp:
        source = GitSource(Path(tmp), str(repo), "main", "unused")
        source.git(
            "fetch", "--depth=1", "--no-tags", "--no-recurse-submodules", "--", str(repo), sha
        )
        version = tomllib.loads(source.blob(sha, "pyproject.toml").decode())["project"]["version"]
        runtime = SimpleNamespace(config={}, source=source)
        if image:
            from_image(source, sha, image)
        else:
            source.builder = env._builder(source, sha)
            source.prepare(sha, None)
            source.verify(sha)
            image = env._runtime(source, sha, version, "")
        env.probe(runtime, sha, dict(image=image, origin=sha, version=version), image)
        print(f"Git snapshot {sha} v{version} verified in {image}")


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--image", help="check an already pulled local image ID instead of building"
    )
    check(Path(__file__).resolve().parents[1], parser.parse_args().image)
