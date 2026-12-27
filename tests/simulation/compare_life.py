"""Compare saved long-life runs without re-running a provider or the database."""

from __future__ import annotations

import argparse
import json
from pathlib import Path


def _read(directory: Path) -> dict[tuple, dict]:
    runs = {}
    for path in sorted(directory.glob("*.json")):
        run = json.loads(path.read_text(encoding="utf-8"))
        key = run["days"], run["persona"], run["mode"]
        if key in runs or not run["probes"] or not run["checks"]:
            raise ValueError(f"重复或不完整的评测 {path}")
        runs[key] = run
    if not runs:
        raise ValueError(f"没有评测记录 {directory}")
    return runs


def _counts(probes: dict) -> str:
    positives = [row for row in probes.values() if row["expected"]]
    negatives = [row for row in probes.values() if not row["expected"]]
    correct = sum(row["seen"] == row["expected"] for row in positives)
    stray = sum(bool(row["seen"]) for row in negatives)
    return f"找对 {correct}/{len(positives)}，误带 {stray}/{len(negatives)}"


def compare(before: Path, after: Path) -> tuple[list[str], bool]:
    """Only compare like-for-like questions. Report opposing changes separately."""
    baseline, candidate = _read(before), _read(after)
    if baseline.keys() != candidate.keys():
        raise ValueError(f"两轮的人设、时长或模式不一致 {baseline.keys() ^ candidate.keys()}")
    lines = []
    regressed = False
    for key, old in baseline.items():
        days, persona, mode = key
        new = candidate[key]
        left, right = old["probes"], new["probes"]
        if left.keys() != right.keys() or old["checks"].keys() != new["checks"].keys():
            raise ValueError(f"{key} 问题或检查点不一致")
        lines.append(f"## {days} 天 · {persona} · {mode}\n")
        lines.append(f"{_counts(left)} → {_counts(right)}\n")
        for q, row in left.items():
            expected = row["expected"]
            if right[q]["expected"] != expected:
                raise ValueError(f"{key} 预期变化，不能比较 {q}")
            a, b = row["seen"], right[q]["seen"]
            if a == b == expected:
                continue
            if a == expected:
                label = "退步"
                regressed = True
            else:
                label = "改善" if b == expected else "待复核"
            lines.append(f"- {label}　{q}　{a} → {b}，预期 {expected}")
        # Event days, scope, receipts and recovered sources must stay observable.
        for name in ("checks", "reminder_day", "archive_days", "reunion_input", "nights"):
            if old[name] != new[name]:
                lines.append(f"- 复核 {name}　{old[name]} → {new[name]}")
                regressed = True
        # A different creative decision, reply or even silence can be appropriate.
        for name in (
            "model", "actions", "schedule", "activity", "outcome", "body", "works", "reply_facts", "reply",
        ):
            if old.get(name) != new.get(name):
                lines.append(f"- 观察 {name}　{old.get(name)} → {new.get(name)}")
        lines.append("")
    return lines, regressed


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("before", type=Path)
    parser.add_argument("after", type=Path)
    args = parser.parse_args()
    try:
        lines, review = compare(args.before, args.after)
    except (KeyError, TypeError, ValueError, OSError) as exc:
        parser.error(str(exc))
    print("\n".join(lines))
    return int(review)


if __name__ == "__main__":
    raise SystemExit(main())
