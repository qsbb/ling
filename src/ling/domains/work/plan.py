"""Optional, versioned dependency graph. Execution evidence belongs to the selected node."""

from datetime import UTC, datetime, timedelta
from graphlib import CycleError, TopologicalSorter
from zoneinfo import ZoneInfo

from sqlalchemy import func, select, tuple_

from ling.domains.work.observations import life_summary
from ling.domains.work.service import (
    Conflict,
    digest,
    ensure,
    record,
    refresh_sources,
    update_progress,
)
from ling.infra.local_time import resolve_local_minute
from ling.infra.models import GoalRow, WorkEvent, WorkRow

LIFE_WORK_LIMIT = 8


async def legacy_inputs(db, w):
    """Recover the last read shown to an old writer, without reopening its prose."""
    p = w.progress
    nodes = {n["name"]: n for n in p.get("plan", [])}
    owners = {v["ref"]: k for k, v in p.get("done", {}).items() if type(v.get("ref")) is int}
    previous = {
        ref: name
        for ref, name in owners.items()
        if name in nodes and "drafts" not in (p.get("evidence_inputs", {}).get(name) or {})
    }
    if not previous:
        return {}
    # Pauses, restarts and commands can intervene without replacing the last
    # observation. A new observation, including a second read, supersedes it.
    replaces = (
        "read",
        "check",
        "artifact",
        "plan",
        "search",
        "invalid",
        "switch",
        "read_tool",
        "read_report",
        "tool_result",
        "tool_blocked",
        "stop_tool",
        "wait_elapsed",
        "goal_updated",
        "knowledge_updated",
        "plan_recovered",
    )
    rows = await db.execute(
        select(
            WorkEvent.seq,
            WorkEvent.revision,
            WorkEvent.kind,
            WorkEvent.data["ref"],
            WorkEvent.data["base"],
        )
        .where(
            WorkEvent.work_id == w.id, WorkEvent.seq <= max(previous), WorkEvent.kind.in_(replaces)
        )
        .order_by(WorkEvent.seq)
    )
    inputs = {}
    seen = revision = prior_seq = None
    for seq, rev, kind, ref, base in rows:
        if kind == "artifact" and seq in previous:
            name = previous[seq]
            node = nodes[name]
            refs = set()
            if seen is not None and revision == rev and prior_seq > (base or 0):
                refs.add(seen)
            if owners.get(base) in node["any_of"] + node["optional"]:
                refs.add(base)
            if refs:
                inputs[name] = refs
        seen = ref if kind in {"read", "check"} and type(ref) is int else None
        prior_seq, revision = seq, rev
    return inputs


async def plan(db, w, steps, assignments):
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
    # A writer can see an adopted report even if the model omits it from requires.
    for key, stamp in w.progress.get("evidence_inputs", {}).items():
        if key in graph:
            graph[key].extend(owners[r] for r in stamp.get("reviews", []) if r in owners)
            graph[key].extend(stamp.get("drafts", {}))
    for key, refs in (await legacy_inputs(db, w)).items():
        if key in graph:
            graph[key].extend(owners.get(ref) for ref in refs)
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
    next_plan = list(nodes.values())
    if next_plan != w.progress.get("plan"):
        old_inputs = w.progress.get("node_inputs", {})
        update_progress(
            w,
            plan_inputs=evidence_inputs(w.progress, next_plan),
            node_inputs={
                k: old_inputs[k]
                if k in stable and k in old_inputs
                else evidence_inputs(w.progress, n)
                for k, n in nodes.items()
            },
        )
    update_progress(
        w,
        plan=next_plan,
        plan_required=False,
        done=done,
        evidence_inputs={
            k: v for k, v in w.progress.get("evidence_inputs", {}).items() if k in done
        },
    )


def ready(p, node):
    """A later alternative may unlock a new write, never justify an earlier one."""
    done = p.get("done", {})
    name = node["name"]

    def sequence(key):
        ref = done.get(key, {}).get("ref")
        return p.get("reviews", {}).get(ref) if isinstance(ref, str) else ref

    cutoff = sequence(name)

    def earlier(key):
        seq = sequence(key)
        return type(seq) is int and seq < cutoff

    if name in done:
        if type(cutoff) is not int:
            return False
        stamp = p.get("evidence_inputs", {}).get(name, {})
        if not isinstance(stamp, dict) or not isinstance(stamp.get("drafts", {}), dict):
            return False
        for key, source in stamp.get("drafts", {}).items():
            if done.get(key) != source or not earlier(key):
                return False

    def available(key):
        return key in done and (cutoff is None or earlier(key))

    return all(map(available, node["requires"])) and (
        not node["any_of"] or any(map(available, node["any_of"]))
    )


def step_results(p):
    results = []
    for node in p.get("plan", []):
        name = node["name"]
        proof = p.get("done", {}).get(name)
        if proof:
            ref = proof["ref"]
            state = "draft" if type(ref) is int else "accepted"
            results.append(dict(name=name, state=state, ref=ref))
        else:
            results.append(dict(name=name, state="ready" if ready(p, node) else "waiting"))
    return results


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
        proof = {"ref": ref, "digest": fp}
        p = w.progress
        drafts = {}
        if type(ref) is int:
            # A deliberate read is an input even when omitted from the plan.
            # A coincidental latest draft on an independent branch is not.
            node = next(n for n in p["plan"] if n["name"] == name)
            declared = node["requires"] + node["any_of"] + node["optional"]
            seen = (p.get("observation") or {}).get("ref")
            for key, source in p.get("done", {}).items():
                if source["ref"] == seen or (key in declared and source["ref"] == p.get("latest")):
                    drafts[key] = source
        update_progress(
            w,
            done={**w.progress.get("done", {}), name: proof},
            evidence_inputs={
                **w.progress.get("evidence_inputs", {}),
                name: evidence_inputs(p, [name, proof], drafts=drafts),
            },
        )


def sufficient(p):
    return not p.get("plan_required") and all(
        not n["required"] or n["name"] in p.get("done", {}) for n in p.get("plan", [])
    )


CANDIDATES = 5


def _occurrence(day, clock, zone):
    """Use the same gap/fold rule as the agenda. Keep sub-minute precision on valid days."""
    minute = clock.hour * 60 + clock.minute
    instant = resolve_local_minute(day, minute, zone)
    local = instant.astimezone(zone)
    if local.date() == day and (local.hour, local.minute) == (clock.hour, clock.minute):
        instant = instant.replace(second=clock.second, microsecond=clock.microsecond)
    return instant


def missed(w, now):
    days = w.source.get("interval")
    if not days or w.progress.get("attempt") or w.source["missed"] != "skip":
        return False
    zone = ZoneInfo(w.source["tz"])
    local = w.wake_at.astimezone(zone)
    start = datetime.fromisoformat(w.source["start"]).astimezone(zone)
    # A spring gap may have shifted this one occurrence. Keep the original time
    # for the next one, unless the current wake was explicitly rescheduled.
    anchor = start if _occurrence(local.date(), start, zone) == w.wake_at.astimezone(UTC) else local
    following = _occurrence(local.date() + timedelta(days=days), anchor, zone)
    return now.astimezone(UTC) >= following


async def eligible(db, w, now):
    """Only offer work that can actually take a decision at this time."""
    from ling.domains.work import jobs

    if (
        w.state != "ready"
        or not w.wake_at
        or w.wake_at > now
        or (w.deadline and w.deadline <= now)
        or w.spent >= w.budget
        or missed(w, now)
    ):
        return False
    if w.source.get("job"):
        job = await jobs.inspect(db, w)
        if not job or job["state"] in jobs.PENDING:
            return False
    return True


def _ready_at(now):
    # This query only narrows the scan. Jobs, missed occurrences and
    # source permissions still need the same checks as an individual work.
    return (
        WorkRow.state == "ready",
        WorkRow.wake_at <= now,
        WorkRow.spent < WorkRow.budget,
        (WorkRow.deadline.is_(None)) | (WorkRow.deadline > now),
    )


async def choices(db, w, now, *, lock=False):
    from ling.domains.work.service import current

    if "inspiration" in w.source:
        return []
    q = select(WorkRow).where(
        WorkRow.source["inspiration"].is_(None),
        WorkRow.actor_id == w.actor_id,
        WorkRow.subject_id == w.subject_id,
        WorkRow.window_id == w.window_id,
        WorkRow.id != w.id,
        *_ready_at(now),
    )
    # Seek from the previous page and wrap around once. Never store another title or text.
    if after := w.progress.get("choice_after"):
        later = tuple_(WorkRow.wake_at, WorkRow.id) > (datetime.fromisoformat(after[0]), after[1])
        q = q.order_by(later.desc())
    q = q.order_by(WorkRow.wake_at, WorkRow.id)
    if lock:
        q = q.with_for_update(read=True)
    result = []
    rows = await db.stream_scalars(q.execution_options(yield_per=CANDIDATES))
    try:
        async for item in rows:
            if await eligible(db, item, now) and await current(db, item):
                result.append(
                    {
                        "id": item.id,
                        "version": item.cursor,
                        "objective": item.objective,
                        "source": item.source["kind"],
                        "deadline": item.deadline.isoformat() if item.deadline else None,
                    }
                )
                if len(result) == CANDIDATES:
                    break
    finally:
        await rows.close()
    return result


async def choices_current(db, w, now, shown, *, writing):
    if not writing:
        return await choices(db, w, now, lock=True) == shown
    # A draft does not depend on the order or availability of other work.
    # Recheck everything the model actually saw, including source withdrawals.
    from ling.domains.work.service import current

    for item in shown:
        row = await db.get(WorkRow, item["id"], with_for_update={"read": True}, populate_existing=True)
        if (
            not row or row.actor_id != w.actor_id or row.window_id != w.window_id
            or row.subject_id != w.subject_id or row.state == "forgotten"
            or row.objective != item["objective"] or row.source["kind"] != item["source"]
            or not await current(db, row)
        ):
            return False
    return True


async def rotate(db, w, choices):
    if len(choices) == CANDIDATES:
        last = await db.get(WorkRow, choices[-1]["id"])
        update_progress(w, choice_after=[last.wake_at.isoformat(), last.id])
    elif w.progress.get("choice_after"):
        update_progress(w, choice_after=None)


async def goal(db, w):
    key = w.source.get("goal")
    g = await db.get(GoalRow, key) if key else None
    if g and g.actor_id == w.actor_id:
        return dict(
            title=g.title,
            state=g.state,
            progress=g.progress,
            note=(g.note or "")[:800],
            revision=g.updated_at.astimezone(UTC).isoformat(),
        )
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
    day = start.date() + timedelta(days=index * days)
    due = _occurrence(day, start, zone)
    if due <= now.astimezone(UTC):
        due = _occurrence(day + timedelta(days=days), start, zone)
    prior = w.progress.get("cycle")
    if not skipped:
        prior = {
            "ref": w.progress.get("verified"),
            "knowledge": w.progress.get("knowledge", {}),
            "revision": w.revision,
            "reviews": w.progress.get("reviews", {}),
            "done": w.progress.get("done", {}),
            "evidence_inputs": w.progress.get("evidence_inputs", {}),
            "retained": w.progress.get("retained", {}),
            "verification": w.progress.get("verification"),
        }
        if link := w.progress.get("prior_read"):
            prior["prior_read"] = link
    w.state = "ready"
    w.revision += 1
    w.epoch += 1
    w.progress = {k: v for k, v in w.progress.items() if k in {"material", "external_blocked"}}
    if prior:
        update_progress(w, cycle=prior)
    w.wake_at = due
    mode = w.delivery["mode"]
    grant = w.source.get("series_delivery") == mode
    w.delivery = {
        "mode": mode,
        "state": "none" if mode == "none" else "pending" if grant else "permission",
    }
    return True


def search_stamp(obs):
    # Equal relevance scores can produce a different order for the same result.
    return digest({item["id"]: item for item in obs["items"]})


def wait_for_change(w, d, view, now):
    """Remember the scope that produced the observation, not a model-supplied query."""
    ensure(not d.until or d.until > now, "等待上限必须是将来时刻")
    until = min((v for v in (d.until, w.deadline) if v), default=None)
    watch = {"condition": d.condition, "until": until.isoformat() if until else None}
    if d.condition == "knowledge_changed":
        obs = w.progress.get("observation")
        ensure(
            obs and obs.get("tool") == "search" and obs == view["上一步观察"],
            "请先实际查阅要等待的资料",
        )
        watch.update(query=obs["query"], stamp=search_stamp(obs))
    else:
        ensure(view["方向"], "没有关联方向")
        watch.update(stamp=digest(view["方向"]), versioned=True)
    update_progress(w, watch=watch)
    w.state = d.condition
    w.wake_at = next_check(now, until)


def next_check(now, until):
    check = now + timedelta(minutes=1)
    return min(until, check) if until else check


def release_wait(db, w, now, event, obs):
    update_progress(w, watch=None, goal_stamp=None, observation=obs)
    w.state = "ready"
    w.wake_at = now
    record(db, w, event)


async def wake_conditions(db, actor, now, *, on_completed):
    from ling.domains.work.service import origin_current, search_observation

    conditions = ("goal_changed", "knowledge_changed")
    check_due = WorkRow.wake_at.is_(None) | (WorkRow.wake_at <= now)
    q = (
        select(WorkRow)
        .where(
            WorkRow.actor_id == actor,
            WorkRow.state.in_((*conditions, "input", "children", "ready")),
            (WorkRow.state == "goal_changed")
            | (WorkRow.deadline <= now)
            | ((WorkRow.state == "knowledge_changed") & check_due)
            | (
                WorkRow.state.in_(("input", "children"))
                & (
                    (WorkRow.progress["knowledge"] != {})
                    | (WorkRow.progress["reviews"] != {})
                    | (WorkRow.progress["done"] != {})
                )
                & check_due
            ),
        )
        .with_for_update(skip_locked=True)
    )
    for w in await db.scalars(q):
        if w.deadline and w.deadline <= now:
            w.state = "expired"
            w.epoch += 1
            w.wake_at = None
            update_progress(w, watch=None, goal_stamp=None)
            record(db, w, "expired")
            continue
        due = not w.wake_at or w.wake_at <= now
        if due:
            if not await origin_current(db, w):
                w.state = "blocked"
                w.wake_at = None
                record(db, w, "blocked")
                continue
            if await refresh_sources(db, w, now, on_completed=on_completed):
                continue
        watch = w.progress.get("watch") or {}
        until = datetime.fromisoformat(watch["until"]) if watch.get("until") else None
        if due:
            w.wake_at = next_check(now, until)
        if w.state not in conditions:
            continue
        query = {"query": watch["query"]} if watch.get("query") else {}
        if until and now >= until:
            release_wait(db, w, now, "wait_elapsed", {"wait_elapsed": w.state, **query})
        elif w.state == "goal_changed":
            current = await goal(db, w)
            if current and not watch.get("versioned"):
                # Existing waits were recorded before directions carried a revision.
                current.pop("revision")
            if digest(current) != watch.get("stamp", w.progress.get("goal_stamp")):
                release_wait(db, w, now, "goal_updated", {"goal_changed": True})
        elif (
            query
            and search_stamp(await search_observation(db, w, watch["query"])) != watch["stamp"]
        ):
            # Only actual search actions bring new excerpts into a model input.
            release_wait(db, w, now, "knowledge_updated", {"knowledge_changed": True, **query})


async def _life_goals(db, actor, linked, now, *, lock):
    """Keep actual work links, then offer both horizons within the existing budget."""
    active = (GoalRow.actor_id == actor, GoalRow.state == "active")
    recent = (GoalRow.updated_at.desc(), GoalRow.id)
    ranks = (
        select(
            GoalRow.id,
            func.row_number().over(partition_by=GoalRow.horizon, order_by=recent).label("position"),
            func.count().over(partition_by=GoalRow.horizon).label("size"),
        )
        .where(*active)
        .subquery()
    )
    # Each horizon keeps its newest option and cycles through older ones
    # without changing their timestamps or recording a fictitious activity.
    rotating = ranks.c.position == now.date().toordinal() % ranks.c.size + 1
    query = (
        select(GoalRow)
        .join(ranks, GoalRow.id == ranks.c.id)
        .where(*active)
        .order_by(
            GoalRow.id.in_(linked).desc(),
            (ranks.c.position == 1).desc(),
            rotating.desc(),
            *recent,
        )
        .limit(LIFE_WORK_LIMIT)
    )
    if lock:
        query = query.with_for_update(of=GoalRow).execution_options(populate_existing=True)
    return list(await db.scalars(query))


async def _life_works(db, actor, now, *, lock, private_current):
    from ling.domains.work.service import (
        TERMINAL,
        current,
        knowledge_current,
        origin_current,
        reviews_current,
    )

    work_query = (
        select(WorkRow)
        .where(
            WorkRow.actor_id == actor, WorkRow.subject_id.is_(None), WorkRow.state != "forgotten"
        )
        .order_by(WorkRow.updated_at.desc(), WorkRow.id)
    )
    if lock:
        # A row lock alone does not refresh an instance retained by this session.
        # Re-read both work and direction state for the final handoff.
        work_query = work_query.with_for_update(read=True).execution_options(populate_existing=True)

    async def visible(query, limit, *, resume_only=False):
        result = []
        rows = await db.stream_scalars(query.execution_options(yield_per=LIFE_WORK_LIMIT))
        try:
            async for w in rows:
                if "inspiration" in w.source and (not private_current or not await private_current(w)):
                    continue
                intact = await current(db, w)
                # A lost draft may leave a record of stopping, never a live choice.
                if not intact and not (
                    w.source["kind"] == "life"
                    and w.state in TERMINAL
                    and await origin_current(db, w)
                    and await knowledge_current(db, w)
                    and await reviews_current(db, w)
                ):
                    continue
                resumable = intact and w.source["kind"] == "life" and await eligible(db, w, now)
                if resume_only and not resumable:
                    continue
                result.append((w, intact, resumable))
                if len(result) == limit:
                    break
        finally:
            await rows.close()
        return result

    recent = await visible(work_query, LIFE_WORK_LIMIT)
    if len(recent) == LIFE_WORK_LIMIT and not any(ready for _, _, ready in recent):
        # Keep recent feedback. Replace only its oldest entry if an older
        # project can still be offered, without giving it execution priority.
        other = work_query.where(
            WorkRow.source["kind"].as_string() == "life",
            WorkRow.id.not_in([w.id for w, _, _ in recent]),
            *_ready_at(now),
        )
        if choice := await visible(other, 1, resume_only=True):
            recent[-1] = choice[0]
    return recent


async def life_view(db, actor, now, *, lock=False, private_current=None, original_choice=None):
    own = []
    linked = {}
    works = await _life_works(db, actor, now, lock=lock, private_current=private_current)
    for w, intact, resumable in works:
        summary = await life_summary(db, w, show_results=intact)
        if "inspiration" in w.source:
            # Only the work itself may receive its prose. A later, unrelated
            # initiative can continue this ID without inheriting that material.
            summary.update(objective="私人创作", 便笺=None, 上次观察={})
            if intact and original_choice and (ref := original_choice(w.source["inspiration"])):
                summary["当时选用的灵感"] = ref
        elif w.source.get("goal"):
            linked[w.id] = w.source["goal"]
        own.append(
            {
                **summary,
                "version": w.cursor,
                "可继续": resumable,
            }
        )
    # Follow real links only after each work and its sources have passed the
    # checks above. A missing, forgotten or retired direction is not a choice.
    goals = await _life_goals(db, actor, set(linked.values()), now, lock=lock)
    available = {g.id for g in goals}
    for item in own:
        if (key := linked.get(item["id"])) in available:
            item["goal_id"] = key
    return {
        "长期方向": [
            {
                "id": g.id,
                "title": g.title,
                "horizon": g.horizon,
                "note": (g.note or "")[:800],
                "revision": g.updated_at.astimezone(UTC).isoformat(),
            }
            for g in goals
        ],
        "自己在做或做过的事": own,
    }


def evidence_inputs(p, proof, *, drafts=None):
    """Bind every source already shown, including indirect influence through notes."""
    refs = p.get("knowledge", {})
    reviews = sorted(p.get("reviews", {}))
    data = [proof, refs]
    stamp = {"sources": sorted(refs)}
    if reviews:
        stamp["reviews"] = reviews
        data.append(reviews)
    if drafts is not None:
        stamp["drafts"] = drafts
        data.append(drafts)
    if link := p.get("prior_read"):
        stamp["prior_read"] = link
        data.append(link)
    return {**stamp, "proof": digest(data)}


def valid_inputs(stamp, proof, valid, *, original=False, prior_read=None):
    if (
        not isinstance(stamp, dict)
        or not isinstance(stamp.get("sources"), list)
        or not all(isinstance(k, str) for k in stamp["sources"])
    ):
        return False
    keys = set(stamp["sources"])
    if not keys <= valid.keys():
        return False
    data = [proof, {key: valid[key] for key in keys}]
    if reviews := stamp.get("reviews"):
        if not original:
            return False
        data.append(reviews)
    if "drafts" in stamp:
        if not isinstance(stamp["drafts"], dict):
            return False
        data.append(stamp["drafts"])
    if "prior_read" in stamp:
        if not original or not prior_read or stamp["prior_read"] != prior_read:
            return False
        data.append(prior_read)
    return stamp.get("proof") == digest(data)


async def free_drafts(db, w, valid):
    """Find every independent draft before the changed source, not just the head."""
    from ling.domains.work.observations import observed_drafts
    from ling.domains.work.service import live_artifact

    p = w.progress
    refs = [int(k) for k in p.get("retained", {})]
    rows = await db.stream_scalars(
        select(WorkEvent)
        .where(
            WorkEvent.work_id == w.id,
            WorkEvent.kind == "artifact",
            WorkEvent.activity_id.is_not(None),
            (WorkEvent.revision == w.revision) | WorkEvent.seq.in_(refs),
        )
        .order_by(WorkEvent.seq)
        .execution_options(yield_per=32)
    )
    keep = {}
    used = set()
    latest = None
    async for batch in rows.partitions(32):
        observed = await observed_drafts(db, w, batch)
        for ev in batch:
            if ev.seq not in observed or ev.data.get("step") or not live_artifact(w, ev):
                continue
            stamp = ev.data.get("basis")
            if stamp is None and ev.seq == p.get("latest"):
                stamp = p.get("draft_inputs")
            proof = {"ref": ev.seq, "digest": ev.data["digest"]}
            if not valid_inputs(stamp, [None, proof], valid):
                continue
            keep[str(ev.seq)] = ev.data["digest"]
            latest = ev.seq
            used.update(stamp["sources"])
    return dict(
        latest=latest,
        retained=keep,
        knowledge={k: valid[k] for k in used},
        plan_required=p.get("plan_required", False),
    )


async def retained(db, w, valid):
    """Carry original drafts, never re-create activity or reuse an old approval."""
    from ling.domains.work.service import artifact

    p = w.progress
    nodes = p.get("plan")
    if not nodes:
        return await free_drafts(db, w, valid)
    basis = p.get("plan_inputs")
    node_inputs = p.get("node_inputs", {})
    needs_plan = p.get("plan_required", False)
    if not valid_inputs(basis, nodes, valid):
        if not valid_inputs(
            basis, nodes, p.get("knowledge", {}), original=True, prior_read=p.get("prior_read")
        ):
            return {"plan_required": True}
        # The new plan itself may have used a withdrawn report. Keep only
        # independently witnessed definitions and require a fresh decision.
        keep = {n["name"] for n in nodes if valid_inputs(node_inputs.get(n["name"]), n, valid)}
        while removed := {
            n["name"]
            for n in nodes
            if n["name"] in keep and not set(n["requires"] + n["any_of"] + n["optional"]) <= keep
        }:
            keep -= removed
        if not keep:
            return {"plan_required": True}
        nodes = [n for n in nodes if n["name"] in keep]
        node_inputs = {n: node_inputs[n] for n in keep}
        keys = {k for stamp in node_inputs.values() for k in stamp["sources"]}
        basis = evidence_inputs({"knowledge": {k: valid[k] for k in keys}}, nodes)
        needs_plan = True
    legacy = await legacy_inputs(db, w)
    done, inputs = {}, {}
    for node in nodes:
        name = node["name"]
        proof = p.get("done", {}).get(name)
        stamp = p.get("evidence_inputs", {}).get(name)
        if (
            not proof
            or type(proof.get("ref")) is not int
            or not valid_inputs(stamp, [name, proof], valid)
        ):
            continue
        ev = await artifact(db, w, proof["ref"])
        if (
            ev
            and ev.activity_id
            and ev.data.get("step") == name
            and ev.data["digest"] == proof["digest"]
        ):
            done[name] = proof
            inputs[name] = stamp
    candidate = {"done": done, "evidence_inputs": inputs}
    available = {proof["ref"] for proof in done.values()}
    while lost := {
        name
        for node in nodes
        if (name := node["name"]) in done
        and (not ready(candidate, node) or not legacy.get(name, set()) <= available)
    }:
        for name in lost:
            available.discard(done[name]["ref"])
            del done[name]
            del inputs[name]
    used = set(basis["sources"])
    for stamp in inputs.values():
        used.update(stamp["sources"])
    return dict(
        plan=nodes,
        plan_inputs=basis,
        node_inputs=node_inputs,
        plan_required=needs_plan,
        evidence_inputs=inputs,
        done=done,
        latest=max((v["ref"] for v in done.values()), default=None),
        retained={str(v["ref"]): v["digest"] for v in done.values()},
        knowledge={k: valid[k] for k in used},
    )
