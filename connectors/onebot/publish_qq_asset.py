"""Trusted operator CLI; run from the NapCat file namespace, never from a chat tool.

Publish an existing sealed directory under the dedicated read-only shared mount:
  python -m connectors.onebot.publish_qq_asset --root ... --key-file ... --object ...
    --actor ... --instance ... --receiver ... --window ... --subject ... --destination ...

The service mounts the same tree read-only and receives the separate publisher HMAC
key as LING_QQ_PUBLISHER_KEY_FILE. Its LING_QQ_PUBLISHED_ROOT points to that shared
tree; local mount paths need not coincide. Nothing below accepts raw filesystem
paths from a model. Store each item in objects/<opaque id> before sealing it.
"""

from __future__ import annotations

import argparse
import hashlib
import hmac
import json
import os
import re
import stat
import time
from pathlib import Path
from typing import Any

ID = re.compile(r"[a-zA-Z0-9_-]{1,56}")
MAX_BYTES = 48 * 1024 * 1024
MAX_FILES = 256


class PublicationError(ValueError):
    pass


def path_ok(p: Path) -> None:
    if not p.is_absolute() or ".." in p.parts or any(x.is_symlink() for x in [*p.parents, p]):
        raise PublicationError("invalid_publication_path")


def key_bytes(path: Path) -> bytes:
    path_ok(path)
    st = path.stat()
    if (
        not stat.S_ISREG(st.st_mode)
        or st.st_nlink != 1
        or st.st_mode & 0o077
        or not 32 <= st.st_size <= 256
    ):
        raise PublicationError("untrusted_key_file")
    return path.read_bytes()


def tree_hash(root: Path, object_id: str) -> tuple[str, int]:
    path_ok(root)
    if not ID.fullmatch(object_id):
        raise PublicationError("invalid_object_name")
    base = root / "objects" / object_id
    path_ok(base)
    if not base.is_dir():
        raise PublicationError("not_a_published_directory")
    h = hashlib.sha256()
    count = size = 0
    for parent, dirs, files in os.walk(base, followlinks=False):
        dirs.sort()
        files.sort()
        for n in [*dirs, *files]:
            p = Path(parent) / n
            st = p.lstat()
            if stat.S_ISLNK(st.st_mode) or (
                not stat.S_ISDIR(st.st_mode) and not stat.S_ISREG(st.st_mode)
            ):
                raise PublicationError("unsafe_asset_entry")
            if st.st_mode & 0o222:
                raise PublicationError("unsealed_asset")
            name = p.relative_to(base).as_posix().encode()
            h.update(len(name).to_bytes(4, "big") + name)
            count += 1
            if count > MAX_FILES or (size := size + st.st_size) > MAX_BYTES:
                raise PublicationError("asset_oversize")
            if stat.S_ISREG(st.st_mode):
                if st.st_nlink != 1:
                    raise PublicationError("linked_asset")
                fd = os.open(p, os.O_RDONLY | os.O_NOFOLLOW)
                with os.fdopen(fd, "rb") as f:
                    before = os.fstat(f.fileno())
                    if (before.st_dev, before.st_ino, before.st_size) != (
                        st.st_dev,
                        st.st_ino,
                        st.st_size,
                    ):
                        raise PublicationError("asset_changed")
                    h.update(hashlib.file_digest(f, "sha256").digest())
    if not count or base.stat().st_mode & 0o222:
        raise PublicationError("empty_or_unsealed_asset")
    return h.hexdigest(), count


def mac(body: dict[str, Any], key: bytes) -> str:
    wire = json.dumps(body, sort_keys=True, separators=(",", ":"), ensure_ascii=False).encode()
    return hmac.new(key, b"ling/qq/native-share/v1\0" + wire, "sha256").hexdigest()


def publish(
    *,
    root: Path,
    key_file: Path,
    object_id: str,
    actor: str,
    instance: str,
    stable_instance: str = "",
    receiver: str,
    window: str,
    subject: str,
    destination: str,
    label: str,
) -> dict:
    path_ok(root)
    path_ok(root / "manifests")
    if not all(
        isinstance(t, str) and 0 < len(t) <= 128
        for t in (actor, instance, receiver, window, subject, destination)
    ):
        raise PublicationError("scope_required")
    if not re.fullmatch(r"[1-9][0-9]{0,19}", destination):
        raise PublicationError("invalid_destination")
    if not label.isprintable() or len(label) > 64 or re.search(r"[/\\:]", label):
        raise PublicationError("invalid_label")
    sha, n = tree_hash(root, object_id)
    data = dict(
        v=1,
        object=object_id,
        actor=actor,
        instance=instance,
        stable_instance=stable_instance,
        receiver=receiver,
        window=window,
        subject=subject,
        destination=destination,
        label=label,
        sha256=sha,
        entries=n,
        until=int(time.time()) + 600,
        native_root=str(root),
    )
    sealed = {"body": data, "hmac": mac(data, key_bytes(key_file))}
    (root / "manifests").mkdir(exist_ok=True, mode=0o700)
    import tempfile

    with tempfile.NamedTemporaryFile("w", dir=root / "manifests", delete=False) as f:
        json.dump(sealed, f)
    os.replace(f.name, root / "manifests" / (object_id + ".json"))
    return sealed


def main() -> None:
    cli = argparse.ArgumentParser(description=__doc__)
    for field in [
        "root",
        "key-file",
        "object",
        "actor",
        "instance",
        "stable-instance",
        "receiver",
        "window",
        "subject",
        "destination",
        "label",
    ]:
        cli.add_argument("--" + field, required=True)
    a = cli.parse_args()
    publish(
        root=Path(a.root),
        key_file=Path(a.key_file),
        object_id=a.object,
        actor=a.actor,
        instance=a.instance,
        stable_instance=a.stable_instance,
        receiver=a.receiver,
        window=a.window,
        subject=a.subject,
        destination=a.destination,
        label=a.label,
    )
    print("Sealed directory published for this destination (10 minutes).")


if __name__ == "__main__":
    main()
