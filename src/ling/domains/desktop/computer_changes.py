"""In-place owner corrections. A reply cannot authorize input or change its audience."""

from __future__ import annotations

import json

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from ling.contracts import computer_use as c
from ling.domains.desktop import computer_use as cu
from ling.infra.models import IdempotencyKey, utcnow
from ling.infra.security import SecretBox


async def change(
    db: AsyncSession,
    device: cu.Device,
    run: cu.Run,
    box: SecretBox,
    body: c.Revise | c.Answer,
    *,
    problem: str,
) -> None:
    key = cu.digest([run.id, str(body.command_id)])
    signature = box.computer_label(body.model_dump_json().encode())
    existing = await db.get(IdempotencyKey, key)
    if existing:
        if existing.result_ref != signature:
            cu.reject("request_id_conflict", "命令编号已用过")
        return
    if run.source != "manual":
        cu.reject("wrong_source", "请到原活动或事项修改约定")
    rev = run.evidence.get("goal_rev", 1)
    if cu.terminal(run) or run.revision != body.expected_revision or rev != body.expected_goal_rev:
        cu.reject("run_changed", "任务已改变，请刷新后再决定")
    if problem:
        cu.reject(problem, "设备或原授权不可用")
    value = cu.unseal(box, run)
    if isinstance(body, c.Answer):
        pending = run.decision
        if (
            run.state != "waiting"
            or not pending
            or pending.get("kind") != "question"
            or pending["id"] != body.decision_id
        ):
            cu.reject("decision_changed", "问题已改变，请刷新后再回答")
        prompt = c.DecisionView.model_validate_json(box.decrypt(pending["preview"]))
        value.setdefault("answers", []).append({"question": prompt.detail, "answer": body.answer})
        run.decision = None
        cu.transition(run, "queued")
    else:
        if body.value is not None and run.check != "value":
            cu.reject("wrong_check", "只能为固定编辑区更换指定稿件")
        old_state = run.state
        old_reason = run.reason
        # A prepared operation can no longer get a permit. An issued one may already
        # have reached the application and must retain its original input slot.
        await cu.interrupt(db, device, run, "revised", pause=True)
        evidence = run.evidence
        if run.seq > evidence.get("goal_start_seq", 0):
            step = await db.scalar(
                select(cu.Step).where(cu.Step.run_id == run.id, cu.Step.seq == run.seq)
            )
            if step is None:
                cu.reject("missing_evidence", "找不到原目标的最后一步，需核对现场")
            evidence = {
                **evidence,
                "previous_action": c.PriorAction.model_validate(
                    dict(
                        goal_rev=rev,
                        seq=step.seq,
                        action=step.action,
                        dispatch=step.dispatch or "unknown",
                        effect=step.effect or "unknown",
                        pending=step.phase == "issued",
                    )
                ).model_dump(),
            }
        # No prior "seen", approval, answer or verified result can fulfil a new goal.
        # Preserve possible side effects even through several consecutive edits.
        keep = (
            "previous_action",
            "release_watch",
            "shared_history",
            "field_stamp",
            "surface_key",
            "output_key",
            "artifact",
            "uncertain",
            "action",
        )
        run.evidence = {
            **{k: evidence[k] for k in keep if k in evidence},
            "goal_rev": rev + 1,
            "goal_start_seq": run.seq,
        }
        value = {
            "goal": body.goal,
            "value": body.value if body.value is not None else value["value"],
        }
        if old_state == "paused":
            run.reason = old_reason
        elif cu.owns_input(device, run):
            run.state, run.reason = "waiting", "prior_effect"
        else:
            run.state, run.reason = "queued", ""
    run.sealed = box.encrypt(json.dumps(value, ensure_ascii=False))
    run.updated_at = utcnow()
    db.add(IdempotencyKey(id=key, scope="computer.command", key=key, result_ref=signature))


def record_previous(run: cu.Run, step: cu.Step) -> bool:
    previous = run.evidence.get("previous_action")
    if not previous or not previous["pending"] or previous["seq"] != step.seq:
        return False
    run.evidence = {
        **run.evidence,
        "previous_action": {
            **previous,
            "pending": False,
            "dispatch": step.dispatch,
            "effect": step.effect,
        },
        "uncertain": step.effect in {"unknown", "partial"},
    }
    if run.state == "waiting" and run.reason == "prior_effect":
        cu.transition(run, "queued")
    return True
