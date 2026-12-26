"""The portable file reader also runs on a Windows service desktop without sending input."""

import io
import os
import sys

import pytest
from connectors.desktop.computer_artifacts import ArtifactWitness, readable
from connectors.desktop.computer_files import Selection
from connectors.desktop.computer_surface import CopyWitness, NotCalled
from PIL import Image

from ling.contracts import computer_use as c


@pytest.fixture
def files(tmp_path):
    root = tmp_path.resolve()
    source = root / "起点.txt"
    source.write_bytes("东岸 🚢".encode())
    return source, root / "西岸地图.json"


def png():
    data = io.BytesIO()
    Image.new("RGB", (101, 80), "blue").save(data, format="PNG")
    return data.getvalue()


@pytest.mark.parametrize(
    ("fmt", "data", "valid"),
    [
        ("json", '{"岸别":"西"}'.encode(), True),
        ("json", b'[{"bridge":2}]', True),
        ("json", b'[{"bridge":2}', False),
        ("json", b'{"a":1,"a":2}', False),
        ("json", b"[NaN]", False),
        ("json", b"[1e3000]", False),
        ("json", b"\xff[]", False),
        ("text", b"\x00x", False),
        ("text", b"  ", False),
        ("text", "渡口 🚢".encode("utf-8-sig"), True),
        ("png", png(), True),
        ("png", png()[:-1], False),
        ("png", png()[:47] + b"!" + png()[48:], False),
        ("png", b"other", False),
    ],
)
def test_decode_exact_format(fmt, data, valid):
    assert readable(data, fmt) is valid


def test_version_binds_content_under_same_size_even_when_time_is_restored(files):
    source, output = files
    witness = ArtifactWitness(source, output, "json")
    assert witness.read("a").output == "missing"
    output.write_bytes(b"[]")
    initial = witness.read("a")
    assert initial.original == "same" and initial.output == "ready"
    assert initial.version_ref and initial == witness.read("a")
    wire = initial.model_dump_json()
    assert (
        source.name not in wire
        and output.name not in wire
        and witness.version.digest.hex() not in wire
    )
    st = output.stat()
    output.write_bytes(b"{}")
    os.utime(output, ns=(st.st_atime_ns, st.st_mtime_ns))
    newer = witness.read("a")
    assert newer.version_ref and newer.version_ref != initial.version_ref
    assert witness.read("b").output == "occupied"
    output.unlink()
    assert witness.read("a").output == "removed"


def test_original_not_overwritten_and_manual_intervention_visible(files):
    source, output = files
    witness = ArtifactWitness(source, output, "json")
    draft = Selection(output.with_name("本机画稿.txt"))
    result = witness.source.create_copy(draft, witness.baseline)
    assert result.identity != witness.baseline.identity
    assert draft.path.read_bytes() == source.read_bytes()
    draft.path.write_bytes(b"other")
    with pytest.raises(FileExistsError):
        witness.source.create_copy(draft, witness.baseline)
    assert witness.read("a").original == "same"
    output.write_bytes(b"[]")
    before = source.stat()
    source.write_bytes(b"x" * before.st_size)
    os.utime(source, ns=(before.st_atime_ns, before.st_mtime_ns))
    assert witness.read("a").original == "changed"
    with pytest.raises(ValueError):
        witness.source.create_copy(Selection(output.with_name("no.txt")), witness.baseline)
    source.unlink()
    assert witness.read("a").original == "unavailable"


def test_dont_adopt_unrelated_files_or_partial_exports(files, monkeypatch):
    source, output = files
    witness = ArtifactWitness(source, output, "json")
    output.write_bytes(b"[]")
    assert witness.read("late").output == "occupied"
    with pytest.raises(ValueError):
        ArtifactWitness(source, output, "json")
    output.unlink()
    witness = ArtifactWitness(source, output, "json")
    assert witness.read("a").output == "missing"
    for data in (b"", b"{", b"not json"):
        output.write_bytes(data)
        assert witness.read("a").output == "incomplete"
    monkeypatch.setattr(c, "MAX_BYTES", 2)
    output.write_bytes(b"[0]")
    assert witness.read("a").output == "limit"
    output.write_bytes(b"[]")
    assert witness.read("a").output == "ready"


def test_link_or_replaced_parent_never_becomes_a_copy(files):
    source, output = files
    folder = output.parent / "exports"
    folder.mkdir()
    target = folder / output.name
    witness = ArtifactWitness(source, target, "text")
    assert witness.read("a").output == "missing"
    os.link(source, target)
    read = witness.read("a")
    assert not read.version_ref and read.original != "same"
    target.unlink()
    folder.rename(folder.with_name("old"))
    folder.mkdir()
    target.write_bytes(b"other")
    assert witness.read("a").output == "unavailable"


@pytest.mark.skipif(sys.platform == "win32", reason="Windows rejects concurrent writes at open")
def test_symlink_and_in_place_race(files):
    source, output = files
    witness = ArtifactWitness(source, output, "text")
    assert witness.read("a").output == "missing"
    output.symlink_to(source)
    assert witness.read("a").output == "unavailable"
    output.unlink()
    output.write_bytes(b"ok")
    with pytest.raises(ValueError), witness.target.open() as (stream, _):
        assert stream.read() == b"ok"
        output.write_bytes(b"xx")


@pytest.mark.skipif(sys.platform != "win32", reason="Win32 share flags and path types")
def test_windows_excludes_live_writer_and_alternate_paths(files):
    source, output = files
    witness = ArtifactWitness(source, output, "json")
    assert witness.read("a").output == "missing"
    with output.open("wb") as out:
        out.write(b"[]")
        out.flush()
        assert witness.read("a").output == "unavailable"
    assert witness.read("a").output == "ready"
    for name in ("export:part", "COM1.txt", "draft.", "export "):
        with pytest.raises(ValueError):
            Selection(source.with_name(name))


@pytest.mark.parametrize("strict", [False, True])
def test_reserve_only_after_input_and_preserve_old_claim_even_on_timeout(files, strict):
    source, output = files
    witness = ArtifactWitness(source, output, "json") if strict else CopyWitness(output)

    def state(run):
        value = witness.read(run)
        return value.output if strict else value

    missing = "missing" if strict else ""
    occupied = "occupied" if strict else "copy_exists"
    assert state("a") == missing
    assert state("b") == missing
    with pytest.raises(NotCalled), witness.reserve("a"):
        pytest.fail("stale observation")
    with pytest.raises(NotCalled), witness.reserve("b"):
        raise NotCalled
    assert state("a") == missing
    with pytest.raises(TimeoutError), witness.reserve("a"):
        raise TimeoutError
    assert state("b") == occupied
    with pytest.raises(NotCalled), witness.reserve("a"):
        raise NotCalled
    assert state("b") == occupied
    output.write_bytes(b"[]")
    assert state("a") == ("ready" if strict else "copy_created")
    if strict:
        seen = witness.read("a")
        assert seen.version_ref
        other = witness.read("b")
        assert other.output == "occupied" and not other.version_ref and not other.saved
        assert witness.read("a") == seen
    assert state("b") == occupied
