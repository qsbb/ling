"""平台动作的即时结果与只读核对共用一笔本地结算。调用方持有事务，结算不派发。"""

from __future__ import annotations

import hashlib
import json
from dataclasses import dataclass
from typing import Any

from connectors.sdk.qq_contract import OUTCOMES
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.ext.asyncio import AsyncSession

from ling.infra.models import DeliveryReceiptRow, IdempotencyKey, Operation, OutboxEvent
from ling.infra.security import new_id

KIND = "qq.capability"
ACTIVITY_TERMINAL = {"observed", "succeeded", "denied", "unsupported", "failed", "cancelled"}
STATES = frozenset((ACTIVITY_TERMINAL - {"cancelled"}) | {"submitted", "waiting_human", "unknown"})
_APPLICATION_CODES = {
    "group_pending",
    "already_member",
    "member_confirmed",
    "application_approved",
    "application_rejected",
    "application_expired",
}


def digest(value: Any) -> str:
    return hashlib.sha256(
        json.dumps(
            value, sort_keys=True, ensure_ascii=False, separators=(",", ":"), allow_nan=False
        ).encode()
    ).hexdigest()


def action_identity(op: Operation) -> str:
    """原提案不随结算结果变化，同一派发的迟到回执仍可核准。"""
    outputs = {"evidence_type", "evidence_ref", "application_receipt"}
    payload = {k: v for k, v in op.payload.items() if k not in outputs}
    return digest([op.id, op.kind, op.actor_id, op.subject_id, str(op.created_at), payload])


def observation_identity(op: Operation) -> str:
    return digest(
        [action_identity(op), op.payload.get("evidence_ref"), op.payload.get("application_receipt")]
    )


async def original_application_current(
    db: AsyncSession, op: Operation, *, lock: bool = False
) -> bool:
    """新申请沿首次提交回执确认原件。旧申请仍须通过操作绑定及原生记录逐项核对。"""
    if "application_receipt" not in op.payload:
        return True
    key = op.payload["application_receipt"]
    if not isinstance(key, str) or not key:
        return False
    original = await db.get(DeliveryReceiptRow, key, populate_existing=True, with_for_update=lock)
    return bool(
        original
        and original.operation_id == op.id
        and original.channel == "onebot"
        and original.state in {"submitted", "unknown"}
        and isinstance(original.action_evidence, dict)
        and original.action_evidence.get("action_identity") == action_identity(op)
        and original.action_evidence.get("evidence_ref") == op.payload.get("evidence_ref")
    )


async def lock_action(db: AsyncSession, op_id: str) -> Operation | None:
    # A lease check may already have loaded this row before a competing transaction finished.
    op = await db.get(Operation, op_id, with_for_update=True, populate_existing=True)
    return op if op and op.kind == KIND else None


async def claim_call_transition(db: AsyncSession, op_id: str, key: str) -> bool:
    """同一原生来电在同一状态只能获得一次不可逆许可，续授权也不能重放。"""
    won = await db.scalar(
        insert(IdempotencyKey)
        .values(id=new_id("idem"), scope="qq_native_call_transition", key=key, result_ref=op_id)
        .on_conflict_do_nothing(index_elements=["scope", "key"])
        .returning(IdempotencyKey.id)
    )
    return won is not None


async def enqueue_activity_receipt(db: AsyncSession, op: Operation) -> None:
    if str(op.payload.get("origin", "")).startswith("activity:") and op.state in ACTIVITY_TERMINAL:
        await db.execute(
            insert(OutboxEvent)
            .values(
                id="qqproof_" + digest([op.id, op.state])[:40],
                topic="qq.action.observed",
                payload={"operation_id": op.id, "contract": 1},
                state="pending",
            )
            .on_conflict_do_nothing(index_elements=["id"])
        )


@dataclass(frozen=True)
class ApplicationReadback:
    receiver: str
    group: str
    code: str
    record_ref: str | None  # 本地不透明标签


@dataclass(frozen=True)
class _Decision:
    state: str
    summary: str
    evidence: dict[str, str]
    receipt_id: str
    advance: bool = True


def _application_result(op: Operation, proof: ApplicationReadback) -> _Decision | None:
    if (
        op.state not in {"submitted", "unknown"}
        or op.payload.get("tool") != "qq_membership_apply"
        or op.payload.get("apply_key") != digest(["onebot", proof.receiver, proof.group])
        or proof.code not in _APPLICATION_CODES
    ):
        return None
    outcome = OUTCOMES[proof.code]
    ref = proof.record_ref
    same = bool(ref and ref == op.payload.get("evidence_ref"))
    kind = ("correlated_" if same else "uncorrelated_") + proof.code
    state = outcome.status if same else "observed"
    summary = outcome.summary
    if not same:
        summary = "已在当前账号核对目标状态，但不能归因于 Ling 的原申请。" + summary
    elif proof.code == "already_member":
        state = "succeeded"
    # 旧的待审画面可以存证，不能覆盖已回读的审批结果。获准本身仍不能证明成员身份。
    stale = proof.code == "group_pending" and op.payload.get("evidence_type") in {
        "application_approved",
        "correlated_application_approved",
    }
    evidence = {"evidence_type": kind, "safe_summary": summary}
    if same and ref:
        evidence["evidence_ref"] = ref
    return _Decision(
        state, summary, evidence, "ui_" + digest([op.id, kind, ref])[:32], same and not stale
    )


def _dispatch_result(op: Operation, report: dict) -> _Decision | None:
    if op.state != "dispatching" and not (
        op.state == "unknown"
        and op.payload.get("evidence_type") == "dispatch_claim_without_receipt"
    ):
        return None
    state = report.get("status")
    if (
        not isinstance(state, str)
        or state not in STATES
        or report.get("operation_id", op.id) != op.id
    ):
        report = {"status": "unknown", "evidence_type": "invalid_receipt"}
    elif state in {"submitted", "succeeded", "observed"} and not report.get("evidence_type"):
        report = {"status": "unknown", "evidence_type": "missing_evidence"}
    evidence = {
        key: str(report[key])[:256] for key in ("evidence_type", "evidence_ref") if report.get(key)
    }
    return _Decision(
        report["status"],
        str(report.get("safe_summary") or report["status"])[:512],
        evidence,
        new_id("rcpt"),
    )


@dataclass(frozen=True)
class Settlement:
    operation: Operation
    receipt: dict | None = None


async def settle_action(
    db: AsyncSession,
    op_id: str,
    channel: str,
    report: dict | ApplicationReadback,
    *,
    expected: str | None = None,
) -> Settlement | None:
    """锁内重取原件。旁证只记回执，只有可归因的合法迁移可推进操作并唤醒活动。"""
    op = await lock_action(db, op_id)
    if op is None:
        return None
    if isinstance(report, ApplicationReadback):
        if (
            channel != "onebot"
            or observation_identity(op) != expected
            or not await original_application_current(db, op, lock=True)
        ):
            return None
        decision = _application_result(op, report)
    else:
        if expected is not None and action_identity(op) != expected:
            return None
        decision = _dispatch_result(op, report)
    if decision is None:
        return Settlement(op)
    receipt = {
        "operation_id": op.id,
        "status": decision.state,
        "evidence_type": decision.evidence.get("evidence_type"),
        "safe_summary": decision.summary,
    }
    if isinstance(report, ApplicationReadback):
        prior = await db.get(DeliveryReceiptRow, decision.receipt_id)
        if prior is not None:
            return Settlement(op, receipt)
    evidence = decision.evidence
    if (
        not isinstance(report, ApplicationReadback)
        and channel == "onebot"
        and op.payload.get("tool") == "qq_membership_apply"
        and decision.state in {"submitted", "unknown"}
    ):
        evidence = {**evidence, "action_identity": action_identity(op)}
        op.payload = {**op.payload, "application_receipt": decision.receipt_id}
    db.add(
        DeliveryReceiptRow(
            id=decision.receipt_id,
            operation_id=op.id,
            channel=channel,
            state=decision.state,
            action_evidence=evidence,
        )
    )
    if decision.advance:
        op.state, op.detail = decision.state, decision.summary
        op.payload = {
            **op.payload,
            **{key: value for key, value in decision.evidence.items() if key != "safe_summary"},
        }
        await enqueue_activity_receipt(db, op)
    return Settlement(op, receipt)
