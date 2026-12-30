"""An explicitly provisioned, actor-private writing desk on the Ling server.

No desktop, repository, interpreter execution, or other actor directory is exposed.
Saves are immutable versions. A file left by an interrupted save cannot be mistaken
for a successful retry (bytes are reread and compared).
"""

from __future__ import annotations

import ast
import errno
import hashlib
import os
import re
import stat
from contextlib import contextmanager
from dataclasses import dataclass
from pathlib import Path

MAX_BYTES = 8192
INVENTORY_LIMIT = 48
_ACTIONS = {"open_work", "save_work", "check_python"}
_NAME = re.compile(r"work-[a-f0-9]{24}\.(?:md|py)")
_DERIVED_NAME = re.compile(r"derived-[a-f0-9]{24}\.md")
_ACTOR = re.compile(r"[A-Za-z0-9_-]{1,128}")


@contextmanager
def _desk(root: Path, actor: str):
    # Directory creation is the owner's grant; the agent never creates the directory.
    if not _ACTOR.fullmatch(actor) or not hasattr(os, "O_NOFOLLOW"):
        raise ValueError("没有可用的专属作品区")
    flags = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW
    parent = os.open(root / "actor-workspaces", flags)
    try:
        fd = os.open(actor, flags, dir_fd=parent)
        try:
            yield fd
        finally:
            os.close(fd)
    finally:
        os.close(parent)


def available(root: Path, actor: str) -> bool:
    try:
        with _desk(root, actor):
            return True
    except (OSError, ValueError):
        return False


def writable(root: Path, actor: str) -> bool:
    try:
        with _desk(root, actor) as fd:
            return not (os.fstatvfs(fd).f_flag & os.ST_RDONLY) and os.access(".", os.W_OK, dir_fd=fd)
    except (OSError, ValueError, NotImplementedError):
        return False


@dataclass(frozen=True)
class DeskStatus:
    files: tuple[str, ...] = ()
    read_error: str = ""
    write_error: str = ""


class WorkVersionConflict(ValueError):
    """An immutable version changed or already contains different bytes."""


def failure_reason(exc: Exception, action: str) -> str:
    """Bounded owner-facing evidence, excluding paths, filenames and text."""
    stage = "作品保存或回读" if action == "save_work" else "作品读取"
    if isinstance(exc, WorkVersionConflict):
        return "作品版本与预期不符，未确认本次内容"
    if isinstance(exc, PermissionError):
        return f"{stage}时权限不足，请检查作品区的访问权限"
    if isinstance(exc, FileNotFoundError):
        return f"{stage}未完成，目录或文件已不存在"
    if isinstance(exc, OSError) and exc.errno == errno.EROFS:
        return "作品区所在的文件系统是只读的，未完成保存"
    if isinstance(exc, OSError) and exc.errno in (errno.ENOSPC, errno.EDQUOT):
        return "作品区存储空间或配额不足，未完成保存"
    if isinstance(exc, UnicodeError):
        return "作品无法按 UTF-8 文本读取"
    if isinstance(exc, ValueError):
        return f"{stage}未通过格式、大小或范围检查"
    return f"{stage}失败，请检查目录和存储状态"


def inspect_desk(root: Path, actor: str) -> DeskStatus:
    """Inspect without creating a directory, probe file, or a new version."""
    try:
        with _desk(root, actor) as folder:
            if not os.access(".", os.X_OK, dir_fd=folder):
                return DeskStatus(read_error="服务没有访问作品区的权限")
            files = tuple(_inventory(folder))
            if os.fstatvfs(folder).f_flag & os.ST_RDONLY:
                problem = "作品区所在的文件系统是只读的"
            elif not os.access(".", os.W_OK, dir_fd=folder):
                problem = "服务没有写入作品区的权限"
            else:
                problem = ""
            return DeskStatus(files, write_error=problem)
    except FileNotFoundError:
        return DeskStatus(read_error="当前角色尚未配置专属作品区")
    except PermissionError:
        return DeskStatus(read_error="服务没有读取作品区的权限")
    except (OSError, ValueError, NotImplementedError):
        return DeskStatus(read_error="作品区无法读取，请检查目录或挂载状态")


def inventory(root: Path, actor: str) -> list[str]:
    with _desk(root, actor) as directory:
        return _inventory(directory)


def _inventory(directory: int) -> list[str]:
    with os.scandir(directory) as listing:
        versions = []
        for entry in listing:
            if not _NAME.fullmatch(entry.name):
                continue
            info = entry.stat(follow_symlinks=False)
            if stat.S_ISREG(info.st_mode) and info.st_nlink == 1 and info.st_size <= MAX_BYTES:
                versions.append((info.st_mtime_ns, entry.name))
        return [name for _, name in sorted(versions, reverse=True)[:INVENTORY_LIMIT]]


def _read(directory: int, file: str, *, derived: bool = False) -> bytes:
    pattern = _DERIVED_NAME if derived else _NAME
    if not isinstance(file, str) or not pattern.fullmatch(file):
        raise ValueError("不在专属作品区内")
    fd = os.open(file, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=directory)
    with os.fdopen(fd, "rb") as handle:
        info = os.fstat(fd)
        if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1 or info.st_size > MAX_BYTES:
            raise ValueError("不是可读作品")
        data = handle.read(MAX_BYTES + 1)
        if len(data) > MAX_BYTES:
            raise ValueError("作品超出读取范围")
        return data


def _receipt(file: str, data: bytes) -> dict:
    content = data.decode("utf-8")
    return {
        "file": file,
        "sha256": hashlib.sha256(data).hexdigest(),
        "text": content[:2400],
        "truncated": len(content) > 2400,
        "bytes": len(data),
    }


def read_work(root: Path, actor: str, file: str) -> dict:
    with _desk(root, actor) as folder:
        return _receipt(file, _read(folder, file))


def repeats_save(previous: dict | None, choice: dict) -> bool:
    """Compare only the immediately preceding, revalidated save, including its full body."""
    if not previous or previous.get("tool") != "workshop" or previous.get("action") != "save_work":
        return False
    form, text = choice.get("format"), choice.get("text")
    return (
        choice.get("action") == "save_work"
        and form in ("md", "py")
        and previous["file"].endswith("." + form)
        and isinstance(text, str)
        and hashlib.sha256(text.encode("utf-8")).hexdigest() == previous["sha256"]
    )


def saved_text(root: Path, actor: str, file: str, digest: str, *, derived: bool = False) -> str:
    """Owner readback of the exact committed version, without expanding model context."""
    with _desk(root, actor) as folder:
        data = _read(folder, file, derived=derived)
    if hashlib.sha256(data).hexdigest() != digest:
        raise WorkVersionConflict("作品版本已变化")
    return data.decode("utf-8")


def derived_digest(root: Path, actor: str, file: str) -> str:
    """Prove a saved version's bytes without exposing its source-dependent content."""
    with _desk(root, actor) as folder:
        return hashlib.sha256(_read(folder, file, derived=True)).hexdigest()


def _version_key(activity: str, revision: int) -> str:
    return hashlib.sha256(f"{activity}:{revision}".encode()).hexdigest()[:24]


def matches_original_save(activity: str, checkpoint: dict, summary: str) -> bool:
    """Check the historical save receipt, without opening a file or assuming it still exists."""
    step = checkpoint.get("step")
    obs = checkpoint.get("observation")
    if type(step) is not int or step < 1 or not isinstance(obs, dict):
        return False
    # The checkpoint is advanced once after perform() reads the newly saved version back.
    key = _version_key(activity, step - 1)
    return bool(
        obs.get("tool") == "workshop" and obs.get("action") == "save_work" and not obs.get("derived")
        and obs.get("file") in (f"work-{key}.md", f"work-{key}.py") and summary == obs.get("summary")
    )


def perform(root: Path, actor: str, activity: str, revision: int, choice: dict, *, derived: bool = False) -> dict:
    action = choice.get("action")
    if action not in _ACTIONS or (derived and action != "save_work"):
        raise ValueError("未知作品动作")
    with _desk(root, actor) as folder:
        if action == "save_work":
            form, text = choice.get("format"), choice.get("text")
            if form not in (("md",) if derived else ("md", "py")) or not isinstance(text, str) or not text.strip():
                raise ValueError("需要作品正文与 md 或 py 格式")
            data = text.encode("utf-8")
            if len(data) > MAX_BYTES:
                raise ValueError("作品过长")
            key = _version_key(activity, revision)
            file = f"derived-{key}.md" if derived else f"work-{key}.{form}"
            try:
                fd = os.open(
                    file, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o600, dir_fd=folder
                )
            except FileExistsError:
                pass
            else:
                with os.fdopen(fd, "wb") as handle:
                    handle.write(data)
                    handle.flush()
                    os.fsync(handle.fileno())
            actual = _read(folder, file, derived=derived)
            if actual != data:
                raise WorkVersionConflict("已有版本与本次内容不一致，没有覆盖")
            summary = "已保存作品新版本并逐字读回"
        else:
            requested = choice.get("file")
            if not isinstance(requested, str):
                raise ValueError("不在专属作品区内")
            file = requested
            actual = _read(folder, file)
            summary = "已打开专属作品"
        result = {
            "tool": "workshop",
            "action": action,
            **_receipt(file, actual),
            "summary": summary,
        }
        if derived:
            # Other workshop readers cannot discover or open these files. The caller
            # retains provenance, and can tell only that these bytes were really saved.
            del result["text"], result["truncated"]
        if action == "check_python":
            if not file.endswith(".py"):
                raise ValueError("只能检查 Python 作品")
            try:
                ast.parse(actual.decode("utf-8"), filename=file)
            except (SyntaxError, ValueError, RecursionError) as exc:
                result.update(
                    syntax_ok=False,
                    summary="Python 语法检查未通过，没有运行程序",
                    diagnostic=f"{type(exc).__name__}: {str(exc)[:240]}",
                )
            else:
                result.update(syntax_ok=True, summary="Python 语法检查通过，没有运行程序或测试")
        return result
