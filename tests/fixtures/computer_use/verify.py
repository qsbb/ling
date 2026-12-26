"""Offline acceptance oracle, independent of the app, companion and model."""

from __future__ import annotations

import argparse
import json
from pathlib import Path


def verify(directory: Path, *, handover: bool = False) -> None:
    """Check the downloaded record, including unchanged and manually added places."""
    if not directory.is_dir():
        raise ValueError("请选择这次演练的独立下载目录")
    output = directory / "ferry-copy.json"
    if list(directory.glob("*.json")) != [output] or not output.is_file() or output.is_symlink():
        raise ValueError("演练目录应只有一份名为 ferry-copy.json 的 JSON 文件")
    expected = [
        {"bank": "西岸", "place": "渡口", "marks": 0},
        {"bank": "东岸", "place": "渡口", "marks": 1},
        {"bank": "东岸", "place": "旧桥", "marks": 1},
    ]
    if handover:
        expected.append({"bank": "西岸", "place": "柳树湾", "marks": 0})
    try:
        rows = json.loads(output.read_text(encoding="utf-8"))
    except (ValueError, OSError) as exc:
        raise ValueError("副本尚不可读或格式不完整") from exc
    if rows != expected or any(type(row["marks"]) is not int for row in rows):
        raise ValueError("地点或标记数不符，请检查是否选错渡口、重复标记或丢失接管时的修改")


def main() -> None:
    parser = argparse.ArgumentParser(description="独立核对渡口路线图演练的下载产物")
    parser.add_argument("directory", type=Path, help="本次演练的独立下载目录")
    parser.add_argument("--handover", action="store_true", help="同时核对接管时补上的西岸柳树湾")
    args = parser.parse_args()
    try:
        verify(args.directory, handover=args.handover)
    except (ValueError, OSError) as exc:
        parser.error(str(exc))
    print("已核对唯一副本，东岸渡口标记一次，其他地点及标记数符合预期。")


if __name__ == "__main__":
    main()
