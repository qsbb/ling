import os

import pytest

from ling.domains.desktop import local_workshop as work


def test_private_zone_is_explicit_and_non_executable(tmp_path):
    root = tmp_path
    assert not work.available(root, "a")
    folder = root / "actor-workspaces" / "a"
    folder.mkdir(parents=True)
    assert work.available(root, "a") and not work.available(root, "b")
    assert not work.available(root, "../a")
    choice = {"action": "save_work", "format": "md", "text": "下一页"}
    saved = work.perform(root, "a", "activity-123", 0, choice)
    assert work.perform(root, "a", "activity-123", 0, choice) == saved
    assert work.read_work(root, "a", saved["file"])["text"] == "下一页"
    with pytest.raises(ValueError):
        work.perform(root, "a", "activity-123", 0, {**choice, "text": "改稿不覆盖"})
    with pytest.raises((OSError, ValueError)):
        work.read_work(root, "b", saved["file"])
    with pytest.raises(ValueError):
        work.read_work(root, "a", "../private.txt")
    external = root / "private"
    external.write_text("private")
    ref = "work-" + "a" * 24 + ".md"
    path = folder / ref
    path.symlink_to(external)
    assert ref not in work.inventory(root, "a")
    with pytest.raises(OSError):
        work.read_work(root, "a", ref)
    path.unlink()
    os.link(external, path)
    with pytest.raises(ValueError):
        work.read_work(root, "a", ref)
