"""Optional, versioned dependency graph. Execution evidence belongs to the selected node."""

from datetime import UTC, datetime, timedelta
from graphlib import CycleError, TopologicalSorter
from zoneinfo import ZoneInfo

from sqlalchemy import select

from ling.domains.work.service import (
    Conflict,
    digest,
    ensure,
    progress_view,
    record,
    refresh_sources,
    update_progress,
)
from ling.infra.models import GoalRow, WorkRow


def plan(w, steps, assignments):
    nodes = {s.name: s.model_dump() for s in steps}
    ensure(len(nodes) == len(steps), "步骤重名")
    graph = {k: v["requires"] + v["any_of"] + v["optional"] for k, v in nodes.items()}
    ensure(all(dep in nodes for refs in graph.values() for dep in refs), "步骤引用不存在")
    try:
        order = list(TopologicalSorter(graph).static_order())
    except CycleError as exc:
        raise Conflict("步骤不能循环依赖") from exc
    # A report can use a draft that was not an explicit prerequisite.
    # Track that dependency even for old assignments without input_step.
    evidence = w.progress.get("done", {})
    owners = {v["ref"]: k for k, v in evidence.items()}
    for a in assignments:
        name = owners.get(a.id)
        source = owners.get(a.package.get("ref"))
        if name in graph and source:
            graph[name].append(source)
    old = {n["name"]: n for n in w.progress.get("plan", [])}
    stable = {key for key in order if nodes[key] == old.get(key)}
    while lost := {key for key in stable if not set(graph[key]) <= stable}:
        stable -= lost
    done = {k: v for k, v in w.progress.get("done", {}).items() if k in stable}
    # A reintroduced step with the same name must earn fresh evidence.
    dropped = len(done) != len(w.progress.get("done", {}))
    if dropped:
        latest = max((v["ref"] for v in done.values() if isinstance(v["ref"], int)), default=None)
        update_progress(
            w, latest=latest, verified=None, note=None, observation=None, discrepancies=[]
        )
    update_progress(w, plan=list(nodes.values()), done=done)
    return dropped


def ready(p, node):
    done = p.get("done", {})
    return all(k in done for k in node["requires"]) and (
        not node["any_of"] or any(k in done for k in node["any_of"])
    )


def resolve(p, name):
    if not name and not p.get("plan"):
        return
    node = next((n for n in p.get("plan", []) if n["name"] == name), None)
    ensure(
        node and name not in p.get("done", {}) and ready(p, node),
        "步骤缺少已核对的前置版本，或已完成",
    )
    return signature(p, name)


def signature(p, name):
    """Bind the assigned node and its dependency versions, not unrelated branches."""
    nodes = {n["name"]: n for n in p.get("plan", [])}
    if not name:
        return None if not nodes else "missing"
    if name not in nodes:
        return "missing"
    branch = {}
    pending = [name]
    while pending:
        key = pending.pop()
        if key in branch:
            continue
        node = nodes[key]
        branch[key] = [node, p.get("done", {}).get(key) if key != name else None]
        pending.extend(node["requires"] + node["any_of"] + node["optional"])
    return digest(branch)


def matches(w, a):
    name = a.package.get("step")
    done = w.progress.get("done", {}).get(name)
    return (
        "plan" in a.package
        and not a.package.get("superseded")
        and (not name or a.state != "accepted" or done is not None)
        and a.package["plan"] == signature(w.progress, name)
        and (not done or done["ref"] == a.id)
        and (
            not a.package.get("input_step")
            or w.progress.get("done", {}).get(a.package["input_step"], {}).get("ref")
            == a.package.get("ref")
        )
    )


def bind(w, name, ref, fp):
    if name:
        update_progress(w, done={**w.progress.get("done", {}), name: {"ref": ref, "digest": fp}})


def sufficient(p):
    return all(not n["required"] or n["name"] in p.get("done", {}) for n in p.get("plan", []))


async def choices(db, w, now, *, lock=False):
    q = (
        select(WorkRow)
        .where(
            WorkRow.actor_id == w.actor_id,
            WorkRow.subject_id == w.subject_id,
            WorkRow.window_id == w.window_id,
            WorkRow.state == "ready",
            WorkRow.id != w.id,
            WorkRow.wake_at <= now,
            (WorkRow.deadline.is_(None)) | (WorkRow.deadline > now),
        )
        .order_by(WorkRow.wake_at, WorkRow.id)
        .limit(5)
    )
    from ling.domains.work.service import current

    if lock:
        q = q.with_for_update(read=True)
    return [
        {
            "id": x.id,
            "objective": x.objective,
            "source": x.source["kind"],
            "deadline": x.deadline.isoformat() if x.deadline else None,
        }
        for x in await db.scalars(q)
        if await current(db, x)
    ]


async def goal(db, w):
    key = w.source.get("goal")
    g = await db.get(GoalRow, key) if key else None
    if g and g.actor_id == w.actor_id:
        return dict(title=g.title, state=g.state, progress=g.progress, note=(g.note or "")[:800])
    return None


def repeat(w, now, *, skipped=False):
    days = w.source.get("interval")
    settled = w.delivery["state"] in {"none", "delivered"} or (
        w.delivery["mode"] == "notify" and w.delivery["state"] == "cancelled"
    )
    if not days or (not skipped and (w.state != "completed" or not settled)):
        return False
    zone = ZoneInfo(w.source["tz"])
    start = datetime.fromisoformat(w.source["start"]).astimezone(zone)
    local = now.astimezone(zone)
    index = max(1, (local.date() - start.date()).days // days)
    due = start + timedelta(days=index * days)
    if due <= local:
        due += timedelta(days=days)
    w.state = "ready"
    w.revision += 1
    w.epoch += 1
    prior = w.progress.get("cycle")
    if not skipped:
        prior = {"ref": w.progress.get("verified"), "knowledge": w.progress.get("knowledge", {})}
    w.progress = {k: v for k, v in w.progress.items() if k in {"material", "external_blocked"}}
    if prior:
        update_progress(w, cycle=prior)
    w.wake_at = due.astimezone(UTC)
    mode = w.delivery["mode"]
    grant = w.source.get("series_delivery") == mode
    w.delivery = {
        "mode": mode,
        "state": "none" if mode == "none" else "pending" if grant else "permission",
    }
    return True


async def wake_conditions(db, actor, now):
    q = (
        select(WorkRow)
        .where(
            WorkRow.actor_id == actor,
            WorkRow.state.in_(("goal_changed", "input", "children", "ready")),
            (WorkRow.state == "goal_changed")
            | (WorkRow.deadline <= now)
            | (
                WorkRow.state.in_(("input", "children"))
                & (WorkRow.progress["knowledge"] != {})
                & (WorkRow.wake_at.is_(None) | (WorkRow.wake_at <= now))
            ),
        )
        .with_for_update(skip_locked=True)
    )
    for w in await db.scalars(q):
        if w.deadline and w.deadline <= now:
            w.state = "expired"
            w.epoch += 1
            w.wake_at = None
            record(db, w, "expired")
            continue
        if w.progress.get("knowledge") and (not w.wake_at or w.wake_at <= now):
            if await refresh_sources(db, w, now):
                continue
            w.wake_at = now + timedelta(minutes=1)
        if w.state == "goal_changed" and digest(await goal(db, w)) != w.progress.get("goal_stamp"):
            w.state = "ready"
            w.wake_at = now
            record(db, w, "goal_changed")


async def life_view(db, actor, *, lock=False):
    from ling.domains.work.service import current

    goal_query = (
        select(GoalRow)
        .where(GoalRow.actor_id == actor, GoalRow.state == "active")
        .order_by(GoalRow.updated_at.desc())
        .limit(8)
    )
    work_query = (
        select(WorkRow)
        .where(
            WorkRow.actor_id == actor, WorkRow.subject_id.is_(None), WorkRow.state != "forgotten"
        )
        .order_by(WorkRow.updated_at.desc())
        .limit(8)
    )
    if lock:
        goal_query = goal_query.with_for_update(read=True)
        work_query = work_query.with_for_update(read=True)
    goals = await db.scalars(goal_query)
    rows = await db.scalars(work_query)
    return {
        "长期方向": [{"id": g.id, "title": g.title} for g in goals],
        "自己在做或做过的事": [
            {
                "id": w.id,
                "objective": w.objective,
                "state": w.state,
                "上次观察": {
                    k: v
                    for k, v in (p.get("observation") or {}).items()
                    if k in {"saved", "ref", "match"}
                },
                "便笺": p.get("note"),
            }
            for w in rows
            if await current(db, w)
            for p in [await progress_view(db, w)]
        ],
    }
