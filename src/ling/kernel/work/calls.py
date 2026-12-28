"""Direct tool attempts. A model proposes one call, the worker owns its actual receipt."""

from __future__ import annotations

from copy import deepcopy
from datetime import timedelta
from difflib import unified_diff

from jsonschema import Draft202012Validator
from sqlalchemy import select

from ling.capabilities.tools import ToolRisk, ToolSpec, build_default_registry
from ling.domains.memory.service import remember_completed_activity
from ling.domains.work.observations import material, observe, record_tool_result, track_progress
from ling.domains.work.service import (
    artifact,
    current,
    digest,
    ensure,
    policy,
    record,
    serialize,
    update_progress,
)
from ling.infra.db import session_scope
from ling.infra.models import WorkAttempt, WorkRow, utcnow
from ling.infra.security import SecretBox, new_id
from ling.kernel.tool_discovery import DISCOVER
from ling.kernel.work import boundaries, domain_tools, remote_tools
from ling.ports.tool_ids import CLOCK_NOW_TOOL_ID
from ling.settings.service import published_dialogue_policy

INSPECT = "work.inspect"


def registry(drafts=None):
    tools = build_default_registry(include_recall=False)

    async def inspect(args):
        text = drafts[args["ref"]]
        lines = text.splitlines()
        note = f"字符 {len(text)}，非空白字符 {len(''.join(text.split()))}，行数 {len(lines)}"
        if "compare" in args:
            old = drafts[args["compare"]]
            diff = unified_diff(
                old.splitlines(),
                lines,
                fromfile=str(args["compare"]),
                tofile=str(args["ref"]),
                lineterm="",
            )
            note += "\n" + ("\n".join(diff) or "逐行内容相同")
        return note

    tools.register(
        ToolSpec(
            INSPECT,
            "1",
            "统计本事项稿件 ref 的字符和行数，可用 compare 指定另一稿，显示从该稿至 ref 的逐行差异。",
            ToolRisk.read_only,
            False,
            True,
            model_callable=True,
            input_schema={
                "type": "object",
                "properties": {
                    name: {"type": "integer", "minimum": 1} for name in ("ref", "compare")
                },
                "required": ["ref"],
                "additionalProperties": False,
            },
        ),
        inspect,
    )
    return tools


async def menu(db, w, settings):
    if "inspiration" in w.source:
        return []
    if not (await published_dialogue_policy(db)).tools_enabled:
        return []
    selected = {CLOCK_NOW_TOOL_ID}
    if w.progress.get("latest"):
        selected.add(INSPECT)
    local = [
        {
            "id": spec.tool_id,
            "version": spec.version,
            "purpose": spec.description,
            "schema": {**spec.input_schema, "additionalProperties": False},
        }
        for spec in registry().list_model_tools()
        if spec.tool_id in selected
    ]
    if assigned := await domain_tools.offer(db, w, settings):
        local.append(assigned)
    remote, _ = await remote_tools.menu(db, w, settings)
    return local + remote


async def prepare(db, w, a, d, now, offered, settings):
    item = next((x for x in offered if x["id"] == d.tool), None)
    ensure(item and Draft202012Validator(item["schema"]).is_valid(d.args), "工具或参数不可用")
    if d.tool == DISCOVER:
        # The current decision already used its own budget. There is no remote attempt to approve.
        _, index = await remote_tools.menu(db, w, settings)
        ensure(index and index.revision == item["version"], "工具目录已变化，请重新查看")
        page = index.checkpoint(d.args, w.progress.get("tool_page"), SecretBox(settings))
        update_progress(w, tool_page=page)
        track_progress(w, {"catalog": index.revision, "matches": page["matches"], "status": page["status"]})
        record(db, w, "tool_discovery", {"status": page["status"], "count": len(page["matches"])})
        return
    refs = (
        [d.args[k] for k in ("ref", "compare") if k in d.args]
        if d.tool in {INSPECT, domain_tools.WRITE, domain_tools.FIELD}
        else []
    )
    ensure(all(type(ref) is int for ref in refs), "稿号必须是整数")
    drafts = await material(db, w, refs)
    ensure(drafts is not None, "稿件不可用")
    ensure(w.spent < w.budget, "工具调用额度不足")
    call = WorkAttempt(
        id=new_id("call"),
        work_id=w.id,
        revision=w.revision,
        epoch=w.epoch,
        runner="tool",
        state="prepared",
        created_at=now,
        expires_at=now + timedelta(minutes=10),
        package={
            "tool": d.tool,
            "args": d.args,
            "refs": refs,
            "input_digest": digest(drafts),
            "definition": digest(item),
            "policy": a.package["policy"],
            "permit": a.package["permit"],
            "focus": a.package["focus"],
        },
    )
    if item.get("approval"):
        if item["kind"] in {"desktop", "video", "computer"}:
            await domain_tools.prepare(db, w, call, item, drafts)
        else:
            effect = await remote_tools.propose(db, w, item, d.args)
            call.package = {**call.package, "effect": effect}
        call.package = {**call.package, "request": remote_tools.signature(call)}
        call.state = "approval"
    db.add(call)
    w.state = "tool"
    w.wake_at = now + timedelta(seconds=30) if call.state == "approval" else now
    update_progress(w, tool_attempt=call.id)
    if w.progress.get("tool_page"):
        # Navigation is for selecting the call. A later decision will see its real receipt.
        w.progress = {k: v for k, v in w.progress.items() if k != "tool_page"}
    record(db, w, "tool_registered", {"target": call.id, "tool": d.tool})


def attached(w, a):
    return (
        w.state == "tool"
        and w.progress.get("tool_attempt") == a.id
        and a.epoch == w.epoch
        and a.revision == w.revision
    )


async def available(db, w, a, settings, now):
    p = a.package
    rev, options = await policy(db, w.actor_id)
    if (
        not attached(w, a)
        or not options.enabled
        or rev != p["policy"]
        or w.actor_id != settings.actor_id
        or now >= a.expires_at
        or (w.deadline and now >= w.deadline)
        or not p["permit"]
        or boundaries.permit(settings, w) != p["permit"]
        or not await current(db, w)
    ):
        return None
    if p.get("effect"):
        if a.state != "approval" and p.get("approved") != remote_tools.signature(a):
            return None
        if not p.get("domain"):
            # Registration already required a visible card. Rebind the exact grant at review
            # and dispatch even if an unrelated installation has since changed the page.
            return await remote_tools.binding(db, w, a, settings)
        if p["request"] != remote_tools.signature(a):
            return None
    offered = await menu(db, w, settings)
    if not any(digest(item) == p["definition"] and item["id"] == p["tool"] for item in offered):
        return None
    drafts = await material(db, w, p["refs"])
    return drafts if drafts is not None and digest(drafts) == p["input_digest"] else None


async def proposal(db, w, a, settings, now):
    if a.state != "approval":
        return None
    offer = await available(db, w, a, settings, now)
    if offer is None:
        return None
    if a.package.get("domain"):
        return await domain_tools.proposal(db, w, a, offer, settings)
    return {
        "kind": offer.card["kind"],
        "name": offer.name,
        "destination": offer.destination,
        "args": a.package["args"],
    }


async def visible(db, w, a, settings):
    if a.revision != w.revision or not a.receipt or a.package.get("superseded"):
        return {}
    if (
        a.package.get("effect")
        and not a.package.get("domain")
        and not await remote_tools.binding(db, w, a, settings)
    ):
        return {}
    if a.package.get("domain") == "computer":
        from ling.domains.work import jobs

        if not await jobs.selected_field(db, w, a):
            return {}
        if a.state == "succeeded":
            result = await jobs.field_result(db, w, a)
            if result.state != "succeeded" or any(
                a.receipt.get(k) != v for k, v in result.receipt().items()
            ):
                return {}
    keys = a.package.get("refs", [])
    drafts = await material(db, w, keys)
    if drafts is None or digest(drafts) != a.package.get("input_digest"):
        return {}
    return a.receipt


async def history(db, w, settings):
    query = (
        select(WorkAttempt)
        .where(
            WorkAttempt.work_id == w.id,
            WorkAttempt.revision == w.revision,
            WorkAttempt.runner == "tool",
        )
        .order_by(WorkAttempt.created_at.desc(), WorkAttempt.id)
        .limit(24)
    )
    rows = []
    for call in await db.scalars(query):
        receipt = await visible(db, w, call, settings)
        rows.append(
            {
                "id": call.id,
                "tool": call.package.get("tool"),
                "state": call.state,
                "readable": bool(receipt) and call.state == "succeeded",
                "at": call.created_at.isoformat(),
            }
        )
    return rows


async def observation(db, w, settings):
    last = w.progress.get("observation")
    if last and last.get("from_cycle"):
        ref = last.get("ref")
        if w.progress.get("prior_read") and ref and ref == w.progress.get("cycle", {}).get("ref"):
            ev = await artifact(db, w, ref, historical=True)
            if ev:
                return {"ref": ref, "body": ev.data["body"], "来源": "上期成品"}
        return {"outcome": "unavailable"}
    if not last or "tool_attempt" not in last:
        return last
    a = await db.get(WorkAttempt, last["tool_attempt"])
    if not a or a.work_id != w.id or a.runner != "tool":
        return None
    receipt = await visible(db, w, a, settings)
    if not receipt:
        return {"outcome": "unavailable"}
    # Only the current, revalidated remote observation needs its query. Keep
    # stored results, event summaries and the list of past calls unchanged.
    p = a.package
    if (
        a.state == "succeeded"
        and p.get("effect")
        and not p.get("domain")
        and p.get("approved") == p["request"]
    ):
        return {**receipt, "args": deepcopy(p["args"])}
    return receipt


async def settle(db, w, a, now, state, receipt=None):
    a.state = state
    if w.state == "forgotten":
        return
    if not attached(w, a):
        record(db, w, "tool_late", {"target": a.id, "state": state})
        return
    w.state = "ready"
    w.wake_at = now
    if w.deadline and now >= w.deadline:
        w.state = "expired"
        w.wake_at = None
    p = a.package
    if w.state == "ready":
        observe(
            w,
            {"tool_attempt": a.id},
            progress=state == "succeeded",
            basis=[p["tool"], p["args"], p["input_digest"]],
        )
    activity_id = await record_tool_result(db, w, a, now, state, receipt)
    if activity_id is not None:
        await remember_completed_activity(db, actor_id=w.actor_id, activity_id=activity_id)


async def busy(db, actor, now):
    return (
        await db.scalar(
            select(WorkAttempt.id)
            .join(WorkRow, WorkRow.id == WorkAttempt.work_id)
            .where(
                WorkRow.actor_id == actor,
                WorkAttempt.runner == "tool",
                WorkAttempt.state == "active",
                WorkAttempt.expires_at > now,
            )
            .limit(1)
        )
        is not None
    )


async def reserve(settings, now):
    async with session_scope() as db:
        await serialize(db, settings.actor_id)
        if await busy(db, settings.actor_id, now) or await db.scalar(
            select(WorkRow.id)
            .where(
                WorkRow.actor_id == settings.actor_id,
                WorkRow.state == "thinking",
                WorkRow.wake_at > now,
            )
            .limit(1)
        ):
            return None
        entry = (
            await db.execute(
                select(WorkRow, WorkAttempt)
                .join(WorkAttempt, WorkAttempt.work_id == WorkRow.id)
                .where(
                    WorkRow.actor_id == settings.actor_id,
                    WorkAttempt.runner == "tool",
                    (WorkAttempt.state == "prepared")
                    | (
                        (WorkAttempt.state.in_(("approval", "waiting_job")))
                        & ((WorkRow.wake_at <= now) | (WorkRow.deadline <= now))
                    )
                    | (
                        WorkAttempt.state.in_(("active", "stopping", "approval", "waiting_job"))
                        & (WorkAttempt.expires_at <= now)
                    ),
                )
                .order_by(WorkAttempt.created_at)
                .limit(1)
                .with_for_update(of=WorkRow, skip_locked=True)
            )
        ).first()
        if not entry:
            return None
        w, a = entry
        if a.state in {"active", "stopping"}:
            lost = "failed" if a.package.get("effect") and not a.package.get("sent") else "unknown"
            await settle(db, w, a, now, lost)
            return a, None
        drafts = await available(db, w, a, settings, now)
        if a.state == "waiting_job":
            finished = await domain_tools.collect(db, w, a, now, permitted=drafts is not None)
            return (a, None) if finished else None
        if drafts is None or w.spent >= w.budget:
            await settle(db, w, a, now, "denied" if drafts is None else "budget")
            return a, None
        if a.state == "approval":
            w.wake_at = min(now + timedelta(seconds=30), a.expires_at)
            return None
        focus = await boundaries.attention(db, w.actor_id, now)
        if focus is None:
            return None
        if focus != a.package["focus"]:
            await settle(db, w, a, now, "denied")
            return a, None
        if a.package.get("domain"):
            if not await domain_tools.enqueue(db, w, a, drafts, now, settings):
                await settle(db, w, a, now, "denied")
            return a, None
        w.spent += 1
        a.state = "active"
        a.expires_at = now + timedelta(seconds=60)
        record(db, w, "tool_started", {"target": a.id})
        return a, drafts


async def dispatch(settings, *, clock=utcnow):
    claimed = await reserve(settings, clock())
    if not claimed:
        return False
    call, inputs = claimed
    if inputs is None:
        return True
    p = call.package

    async def mark():
        async with session_scope() as db:
            w = await db.get(WorkRow, call.work_id, with_for_update=True)
            a = await db.get(WorkAttempt, call.id)
            now = clock()
            if (
                a.state != "active"
                or a.package.get("sent")
                or await available(db, w, a, settings, now) != inputs
                or await boundaries.attention(db, w.actor_id, now) != p["focus"]
            ):
                return False
            a.package = {**a.package, "sent": True}
            record(db, w, "tool_dispatch", {"target": call.id})
        return True

    if p.get("effect"):
        state, receipt = await remote_tools.execute(settings, call, inputs, mark)
    else:
        tools = registry(inputs)
        spec = tools.spec(p["tool"])
        result = await tools.call_untruncated(p["tool"], p["args"], internal_call_id=call.id)
        limit = spec.model_result_chars
        state = result.outcome.value
        receipt = {
            "data": result.output[:limit],
            "truncated": len(result.output) > limit,
            "untrusted": result.untrusted,
            "observed_at": result.observed_at.isoformat(),
        }
    async with session_scope() as db:
        w = await db.get(WorkRow, call.work_id, with_for_update=True)
        a = await db.get(WorkAttempt, call.id)
        now = clock()
        if a.state not in {"active", "stopping"}:
            return True
        if a.state != "active" or await available(db, w, a, settings, now) is None:
            await settle(db, w, a, now, "unknown" if state == "unknown" else "discarded")
        else:
            await settle(db, w, a, now, state, receipt)
    return True
