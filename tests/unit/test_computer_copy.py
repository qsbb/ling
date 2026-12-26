"""A saved file alone cannot verify its contents or that a second copy was not produced."""

import json

import pytest

from tests.fixtures.computer_use.verify import verify


@pytest.mark.parametrize(
    "change", ["duplicate", "wrong_bank", "double_mark", "lost_edit", "partial"]
)
def test_ferry_verifier_rejects_incorrect_application_output(tmp_path, change):
    rows = [
        dict(bank="西岸", place="渡口", marks=0),
        dict(bank="东岸", place="渡口", marks=1),
        dict(bank="东岸", place="旧桥", marks=1),
        dict(bank="西岸", place="柳树湾", marks=0),
    ]
    file = tmp_path / "ferry-copy.json"
    file.write_text(json.dumps(rows))
    verify(tmp_path, handover=True)
    if change == "duplicate":
        (tmp_path / "ferry-copy (1).json").write_bytes(file.read_bytes())
    elif change == "wrong_bank":
        rows[0]["marks"], rows[1]["marks"] = 1, 0
    elif change == "double_mark":
        rows[1]["marks"] = 2
    elif change == "lost_edit":
        rows.pop()
    file.write_text("[" if change == "partial" else json.dumps(rows))
    with pytest.raises(ValueError):
        verify(tmp_path, handover=True)
