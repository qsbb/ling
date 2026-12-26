"""Owner view of bounded action receipts, never model reasoning or message bodies."""

from datetime import UTC, datetime
from typing import Literal

from fastapi import APIRouter, Request
from pydantic import BaseModel, ConfigDict, Field
from sqlalchemy import exists, select

from ling.api.deps import ConfigDep, DbSession, SettingsDep
from ling.api.errors import LingError
from ling.api.guards import OwnerAuth, OwnerWrite
from ling.api.routes.settings import PublishBody, publish
from ling.audit import audit_event
from ling.contracts.v1 import ErrorCode
from ling.infra.computer_use import ComputerGrant, ComputerRun
from ling.infra.models import (
    ActivityRow,
    Operation,
    PromptSnapshot,
    SessionPolicyRow,
    Window,
    utcnow,
)
from ling.kernel import mcp_tools
from ling.kernel.visibility import GROUP_VISIBILITY, is_group_visibility
from ling.settings.window_policy import lock_dialogue_config

router = APIRouter(prefix="/settings/tool-activity", tags=["tools"])
_LEGACY = ("tools_enabled", "browser_search_enabled", "bilibili_search_enabled",
           "group_reply_delivery_enabled", "proactive_delivery_enabled")
_SOURCES = ("browser", "bilibili", "brave")
_TOOLS = (
    "clock.now", "web.search", "knowledge.search", "media.watch_video", "memory.experience",
    "memory.shared_arrangement", "memory_current_fact", "memory_source", "qq_send_msg",
    "qq_delete_msg", "qqbot_c2c_reply", "qqbot_recall_own", "unoffered",
)
_RESULTS = (
    "awaiting_confirmation", "denied", "submitted", "observed", "dispatching",
    "succeeded", "failed", "blocked", "timeout", "unknown", "pending", "needs_confirmation",
    "proposed", "rejected", "cancelled", "expired", "unsupported", "empty", "skipped",
)


def _visible(actor: str):
    return (
        Window.actor_id == actor, Window.archived.is_(False), Window.recovery_owner_subject_id.is_(None),
        ~exists().where(SessionPolicyRow.subject_id == Window.subject_id, SessionPolicyRow.mode == "sealed"),
    )


def _scope(row) -> dict:
    return {
        "window_id": row.id, "channel": row.channel, "group": is_group_visibility(row.visibility),
        "revision": row.external_tools_revision, "paused": row.external_tools_paused,
    }


def _step(item: dict, *, rejected: bool = False) -> dict:
    name = item.get("tool_id")
    if not isinstance(name, str) or name not in _TOOLS:
        name = "mcp" if isinstance(name, str) and name.startswith("mcp_") else "plugin"
    state = "rejected" if rejected else item.get("outcome")
    step = {"tool": name, "status": state if state in _RESULTS else "unknown"}
    if name == "web.search":
        if item.get("source") in _SOURCES:
            step["source"] = item["source"]
        if (state == "succeeded" and item.get("search_state") in ("empty", "unreadable", "open")) or item.get("search_state") == "limited":
            step["result"] = item["search_state"]
    if name in {"qq_send_msg", "qqbot_c2c_reply"}:
        for key in ("send", "recall"):
            if item.get(key) in _RESULTS:
                step[key] = item[key]
    return step


def _steps(evidence: dict) -> list[dict]:
    batches = {}
    for key in ("executed", "rejected"):
        rows = evidence.get(key)
        batches[key] = [row for row in rows[:24] if isinstance(row, dict)] if isinstance(rows, list) else []
    order = evidence.get("order")
    if not isinstance(order, list) or any(order.count(k) != len(rows) for k, rows in batches.items()):
        order = [key for key, rows in batches.items() for _ in rows]
    return [_step(batches[key].pop(0), rejected=key == "rejected") for key in order
            if isinstance(key, str) and batches.get(key)]


def _independent_steps(receipts: list) -> tuple[datetime | None, list[dict]]:
    steps: list[dict] = []
    at = None
    for item in receipts[-8:]:
        if not isinstance(item, dict) or not item.get("receipt_ref") or item.get("source") not in _SOURCES:
            continue
        try:
            stamp = datetime.fromisoformat(str(item.get("at")))
        except ValueError:
            continue
        if stamp.tzinfo is None:
            continue
        at = stamp.astimezone(UTC)
        step = _step({"tool_id": "web.search", "outcome": item.get("status"), "source": item["source"]})
        reading = item.get("reading")
        if isinstance(reading, dict) and reading.get("kind") in ("text", "frames"):
            # Keep the detailed, private observation on the activity itself.
            step["tool"] = "web.read" if reading["kind"] == "text" else "media.sample_frames"
        steps.append(step)
    return at, steps


def _computer_status(state: str, outcome: str, reason: str) -> str:
    if state == "ended":
        if reason in ("stopped", "rejected"):
            return "unknown" if outcome == "unresolved" else "cancelled"
        return {
            "achieved": "succeeded", "explored": "observed", "unresolved": "unknown",
            "already_satisfied": "already_satisfied",
        }.get(outcome, "incomplete")
    if state == "waiting":
        return "pending" if reason == "input_busy" else "awaiting_confirmation"
    return state if state in {"paused", "running", "queued", "stopping"} else "unknown"


async def _computer_events(session, actor, user):
    # Select only lifecycle facts. Neither the goal, scope label, draft, decision
    # nor the native observation belongs in a generic tools view.
    run = ComputerRun
    window = run.binding["window_id"].as_string()
    readable = select(Window.id).where(*_visible(actor), Window.subject_id == user.subject_id)
    rows = await session.execute(
        select(run.id, run.source, run.updated_at, run.state, run.outcome, run.reason)
        .join(ComputerGrant, run.grant_id == ComputerGrant.id)
        .where(
            run.actor_id == actor, ComputerGrant.actor_id == actor,
            ComputerGrant.owner == user.id, run.source.in_(("manual", "life", "work")),
            window.is_(None) | window.in_(readable),
        )
        .order_by(run.updated_at.desc()).limit(50)
    )
    return [
        {
            "id": key, "at": at, "scope": None, "computer": source,
            "steps": [{"tool": "computer_use", "status": _computer_status(state, outcome, reason)}],
        }
        for key, source, at, state, outcome, reason in rows
    ]


@router.get("")
async def activity(auth: OwnerAuth, session: DbSession, settings: SettingsDep, config: ConfigDep) -> dict:
    actor = settings.actor_id
    active = await config.effective()
    scope = (Window.id, Window.channel, Window.visibility, Window.external_tools_paused, Window.external_tools_revision)
    paused = (await session.execute(select(*scope).where(
        *_visible(actor), Window.external_tools_paused.is_(True), Window.visibility != GROUP_VISIBILITY,
    ).order_by(Window.updated_at.desc()))).all()
    events = await _computer_events(session, actor, auth.user)
    mcp_turns: set[str] = set()
    operations = await session.execute(select(*scope, Operation)
        .join_from(Operation, Window, Window.id == Operation.payload["source"].as_string())
        .where(*_visible(actor), Operation.kind == mcp_tools.KIND, Operation.actor_id == actor,
               Operation.subject_id == Window.subject_id)
        .order_by(Operation.created_at.desc()).limit(50))
    for row in operations:
        op = row.Operation
        mcp_turns.add(op.payload["turn"])
        state = await mcp_tools.visible_status(session, settings, op)
        events.append({"id": op.id, "scope": _scope(row), "at": op.created_at,
                       "steps": [{"tool": "mcp", "status": state}],
                       "review": state == mcp_tools.WAIT and op.subject_id == auth.user.subject_id})
    # Project just the evidence, never the complete snapshot. Each turn can include several sources.
    evidence = PromptSnapshot.payload["tool_evidence"]
    snapshots = await session.execute(select(*scope, PromptSnapshot.id.label("event_id"),
        PromptSnapshot.turn_id, PromptSnapshot.created_at, evidence.label("evidence"))
        .join_from(PromptSnapshot, Window, Window.id == PromptSnapshot.window_id)
        .where(*_visible(actor), PromptSnapshot.actor_id == actor, PromptSnapshot.expires_at > utcnow(),
               evidence.is_not(None))
        .order_by(PromptSnapshot.created_at.desc(), PromptSnapshot.id.desc()).limit(200))
    for row in snapshots:
        if isinstance(row.evidence, dict) and (steps := _steps(row.evidence)):
            if row.turn_id in mcp_turns:
                steps = [step for step in steps if step["tool"] != "mcp"]
            if not steps:
                continue
            events.append({"id": row.event_id, "at": row.created_at, "scope": _scope(row), "steps": steps})
    searches = ActivityRow.checkpoint["public_searches"]
    independent = await session.execute(select(ActivityRow.id, searches).where(
        ActivityRow.actor_id == actor, searches.is_not(None),
    ).order_by(ActivityRow.updated_at.desc()).limit(48))
    for activity_id, records in independent:
        if isinstance(records, list):
            at, steps = _independent_steps(records)
            if at and steps:
                events.append({"id": activity_id, "at": at, "scope": None, "steps": steps})
    events.sort(key=lambda event: (bool(event.get("review")), event["at"]), reverse=True)
    return {
        "events": events[:50], "limits": [_scope(row) for row in paused],
        "legacy": [key for key in _LEGACY if not getattr(active.dialogue, key)],
        "revision": active.revision,
    }


class LimitChange(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)
    revision: int = Field(ge=0)
    paused: bool


@router.put("/windows/{window_id}")
async def limit_window(window_id: str, body: LimitChange, auth: OwnerWrite,
                       session: DbSession, settings: SettingsDep) -> dict:
    row = await session.scalar(select(Window).where(
        *_visible(settings.actor_id), Window.id == window_id, Window.visibility != GROUP_VISIBILITY,
    ).with_for_update())
    if row is None:
        raise LingError(ErrorCode.not_found, "会话不可用", status_code=404)
    if row.external_tools_revision != body.revision:
        raise LingError(ErrorCode.conflict, "会话限制已变化，请刷新后再试", status_code=409)
    if row.external_tools_paused != body.paused:
        row.external_tools_paused = body.paused
        row.external_tools_revision += 1
        await session.flush()
        audit_event("window_tool_limit", actor=auth.user.id, target_type="window", target_id=row.id,
                    attributes={"paused": body.paused, "revision": row.external_tools_revision})
    return _scope(row)


class Restore(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)
    revision: int = Field(ge=0)
    key: Literal["tools_enabled", "browser_search_enabled", "bilibili_search_enabled",
                 "group_reply_delivery_enabled", "proactive_delivery_enabled"]


@router.post("/restore")
async def restore(body: Restore, request: Request, auth: OwnerWrite, config: ConfigDep, session: DbSession) -> dict:
    await lock_dialogue_config(session)
    current = await config.effective()
    if current.revision != body.revision or getattr(current.dialogue, body.key):
        raise LingError(ErrorCode.conflict, "限制已变化，请刷新后再试", status_code=409)
    draft = await config.save_draft(dialogue={body.key: True}, created_by=auth.user.id, note="解除全局限制")
    return await publish(PublishBody(revision=draft.revision), request, auth, config, session)


class McpDecision(BaseModel):
    model_config = ConfigDict(extra="forbid")
    digest: str = Field(pattern=r"^[a-f0-9]{64}$")


@router.get("/mcp/{op_id}")
async def review_mcp(op_id: str, auth: OwnerAuth, settings: SettingsDep) -> dict:
    try:
        return await mcp_tools.review(settings, op_id, auth.user.subject_id)
    except (OSError, ValueError) as exc:
        raise LingError(ErrorCode.conflict, "该请求已失效或无法核实，未执行", status_code=409) from exc


@router.post("/mcp/{op_id}/{decision}")
async def decide_mcp(op_id: str, decision: Literal["confirm", "cancel"], body: McpDecision,
                     auth: OwnerWrite, settings: SettingsDep) -> dict:
    try:
        result = await mcp_tools.review(settings, op_id, auth.user.subject_id,
                                        decision=decision, digest=body.digest)
    except (OSError, ValueError) as exc:
        raise LingError(ErrorCode.conflict, "该请求已处理或已失效，请刷新核对", status_code=409) from exc
    audit_event("mcp_decision", actor=auth.user.id, target_type="operation", target_id=op_id,
                attributes={"decision": decision, "status": result["status"]})
    return result
