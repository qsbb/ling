"""A local edit check applies to one output version. Pixels stay on the device."""

import io
from dataclasses import replace

import pytest
from connectors.desktop.computer_export import Export
from PIL import Image, PngImagePlugin

from ling.contracts import computer_use as c


def picture(*changes, size=(12, 10), note="", mode="RGBA"):
    image = Image.new(mode, size)
    for location, value in changes:
        image.putpixel(location, value)
    buffer = io.BytesIO()
    metadata = PngImagePlugin.PngInfo()
    metadata.add_text("description", note)
    image.save(buffer, "PNG", pnginfo=metadata)
    return buffer.getvalue()


@pytest.fixture
def region(tmp_path):
    root = tmp_path.resolve()
    f = root / "起点.png"
    f.write_bytes(picture())
    return Export(
        f,
        root / "改图.png",
        root / "送审.png",
        "png",
        area=c.Crop(x=1, y=3, width=5, height=6),
    )


MARK = (30, 150, 255, 255)


@pytest.mark.parametrize(
    "modified, result",
    [
        (picture(), "unchanged"),
        (picture(note="标注好了"), "unchanged"),
        (picture(((2, 5), (150, 105, 140, 0))), "unchanged"),
        (picture(((1, 3), MARK)), "matches"),
        (picture(((5, 8), MARK)), "matches"),
        (picture(((3, 7), MARK), ((6, 7), MARK)), "outside"),
        (picture(((3, 7), MARK), ((4, 9), MARK)), "outside"),
        (picture(((0, 0), (0, 0, 0, 255))), "outside"),
        (picture(size=(10, 12)), "resized"),
        (picture(mode="I;16"), "unsupported"),
    ],
)
def test_only_visible_changes_in_chosen_rectangle_reach_review(region, modified, result):
    evidence, _ = region.selections()
    assert evidence.read("t").output == "missing"
    region.output.write_bytes(modified)
    view = evidence.read("t")
    assert view.output == "ready" and view.region == result and view.version_ref
    summary = view.model_dump(exclude_none=True)
    assert set(summary) == {"version_ref", "original", "output", "region"}
    assert view == evidence.read("t")


def test_opaque_rgb_changes_and_transparent_changes_are_compared(region):
    region.original.write_bytes(picture(((2, 3), MARK), ((9, 2), MARK)))
    check, _ = region.selections()
    check.read("t")
    red = (255, 50, 30, 255)
    region.output.write_bytes(picture(((2, 3), red), ((9, 2), MARK)))
    assert check.read("t").region == "matches"
    region.output.write_bytes(picture(((2, 3), red), ((9, 2), red)))
    assert check.read("t").region == "outside"


def test_only_approved_region_change_can_be_retained_and_failures_do_not_reuse_proof(region):
    check, _ = region.selections()
    check.track(region.original.parent / "版本")
    check.read("t")
    region.output.write_bytes(picture(((5, 8), MARK)))
    previous = check.read("t")
    assert previous.region == "matches"
    region.output.write_bytes(b"incomplete")
    partial = check.read("t", previous.version_ref)
    assert not partial.region and partial.output == "incomplete" and not partial.saved
    region.output.write_bytes(picture(((9, 8), MARK)))
    other = check.read("t", previous.version_ref)
    assert other.region == "outside" and not other.saved
    assert not check.read("t", other.version_ref).saved
    assert check.project.list_versions()[0] == 1
    region.output.write_bytes(picture(((1, 3), MARK)))
    corrected = check.read("t", previous.version_ref)
    assert corrected.version_ref != previous.version_ref and corrected.region == "matches"
    assert not corrected.saved
    assert check.read("t", corrected.version_ref).saved.number == 2
    region.output.unlink()
    assert not check.read("t").region


def test_choose_area_at_terminal_or_keep_existing_format_only_check(region, monkeypatch):
    def choose(box):
        lines = iter([str(region.original), str(region.draft), str(region.output), "", box, "YES"])
        monkeypatch.setattr("builtins.input", lambda _: next(lines))
        return Export.ask("png")

    assert choose("1 3 5 6") == region
    for invalid in ("1 3", "1 2 -1 0", "1.1 3 4 5", "unknown", "1 2 3 4 5"):
        with pytest.raises(ValueError, match="区域"):
            choose(invalid)
    plain = choose("")
    assert plain == replace(region, area=None)
    witness, _ = plain.selections()
    witness.read("t")
    region.output.write_bytes(picture(size=(10, 12)))
    view = witness.read("t")
    assert view.output == "ready" and not view.region


def test_incompatible_baseline_rejected_before_creating_any_file(region):
    for variant in [
        replace(region, fmt="json"),
        replace(region, area=c.Crop(x=1, y=2, width=12, height=5)),
    ]:
        with pytest.raises(ValueError):
            variant.selections()
    for bad in (b"not a png", picture(mode="I;16")):
        region.original.write_bytes(bad)
        with pytest.raises(ValueError):
            region.selections()
    assert not region.output.exists() and not region.draft.exists()


def test_only_guided_png_can_require_region_and_saved_version_needs_it_to_match():
    scope = dict(scope_ref="t", label="画图", kind="window", actions=["invoke"], check_region=True)
    assert c.Scope(**scope, artifact="png", guarded_copy=True).check_region
    for args in ({"artifact": "png"}, {"guarded_copy": True, "artifact": "json"}):
        with pytest.raises(ValueError):
            c.Scope(**scope, **args)
    with pytest.raises(ValueError):
        c.ArtifactRead(original="same", output="missing", region="matches")
    with pytest.raises(ValueError):
        c.ArtifactRead(
            original="same",
            output="ready",
            version_ref="entry",
            region="outside",
            saved=c.SavedVersion(project_ref="p", base=1, number=2, separate=False),
        )
