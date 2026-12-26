"""Keep output observations independent of input receipts and human judgement."""

from __future__ import annotations

import json

from ling.contracts import computer_use as c
from ling.domains.desktop import computer_use as cu


def retain(box, run: cu.Run) -> str | None:
    if run.check != "artifact" or not run.decision:
        return None
    review = run.decision
    if review.get("approved") and review["kind"] == "review":
        return json.loads(box.decrypt(review["pending"])).get("keep")
    return None


def observe(db, box, run: cu.Run, grant: cu.Grant, obs: c.Observation, pairing: int) -> bool:
    """True only if input may still be considered. Never retry into a populated slot."""
    current = obs.artifact
    if not current or not obs.output_ref:
        raise ValueError("缺少成果证据")
    output_key = cu.digest([pairing, "copy", obs.output_ref])
    if run.evidence.get("output_key", output_key) != output_key:
        run.decision = None
        cu.transition(run, "paused", "target_changed")
        return False
    history = run.evidence.get("artifact", {})
    previous = history.get("stamp")
    stamp = (
        box.computer_label(f"{run.id}:{output_key}:{current.version_ref}".encode())
        if current.version_ref
        else None
    )
    number = history.get("version", 0) + int(bool(stamp and previous != stamp))
    output = current.output
    if output == "missing" and history.get("occupied"):
        output = "removed"
    if output == "ready" and not history.get("baseline"):
        output = "occupied"
    facts = {
        "original": current.original,
        "output": output,
        "region": current.region if output == "ready" else None,
        "version": number,
        "stamp": stamp,
        "baseline": bool(
            history.get("baseline") or (output == "missing" and current.original == "same")
        ),
        "occupied": bool(history.get("occupied") or output not in {"missing", "unavailable"}),
    }
    run.evidence = {**run.evidence, "artifact": facts, "output_key": output_key}
    if current.original != "same" or output not in {"missing", "ready"}:
        run.decision = None
        reason = (
            "original_" + current.original if current.original != "same" else "output_" + output
        )
        cu.transition(run, "paused", reason)
        return False
    if output == "missing":
        return True
    if grant.policy["scope"].get("check_region") and current.region != "matches":
        run.decision = None
        cu.transition(run, "paused", "region_" + (current.region or "unsupported"))
        return False
    binding = {"version": stamp, "goal_rev": run.evidence.get("goal_rev", 1)}
    project = grant.policy["scope"].get("project")
    if project:
        binding["keep"] = current.version_ref
    review = run.decision
    if review and review["kind"] == "review" and review.get("approved"):
        accepted = json.loads(box.decrypt(review["pending"]))
        if accepted == binding:
            if project and not current.saved:
                run.decision = None
                cu.transition(run, "paused", "version_unavailable")
                return False
            run.evidence = {
                **run.evidence,
                **({"saved": current.saved.model_dump()} if current.saved else {}),
                "accepted_version": stamp,
                "proof": "accepted",
                "acceptance": review["id"],
            }
            outcome = (
                "already_satisfied"
                if run.seq == run.evidence.get("goal_start_seq", 0)
                else "achieved"
            )
            cu.end(db, run, "reviewed", outcome)
            return False
    changed = bool(previous and previous != stamp)
    prior = run.evidence.get("goal_rev", 1) > 1 and run.evidence.get("goal_start_seq") == run.seq
    cu.decision(
        box,
        run,
        "review",
        target=grant.policy["scope"]["label"],
        detail=("文件已变化，请重新查看。" if changed else "")
        + ("更正后没有发出新输入，导出可能属于原目标。" if prior else "")
        + f"请在本机打开导出文件，确认第 {number} 个可读版本符合当前目标。"
        + ("需要另做时，请拒绝并结束，保留旧文件，再用副本引导从原件开始。" if prior else "")
        + ("通过后将在本机项目中保存这一版。" if project else ""),
        pending=binding,
    )
    return False
