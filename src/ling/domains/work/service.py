"""Durable control and audience checks. All mutations serialize on the work row."""

from datetime import UTC

from sqlalchemy import delete, select, text

from ling.domains.awareness.service import AwarenessService, IsolationMode
from ling.domains.delivery_keys import digest
from ling.infra.memory_privacy import active_message, open_purge_exists
from ling.infra.models import (
    GoalRow,
    MemoryPurgeTombstone,
    Message,
    Window,
    WorkAttempt,
    WorkEvent,
    WorkPolicy,
    WorkRow,
    utcnow,
)
from ling.infra.security import new_id
from ling.infra.work_trial import WorkTrial

from . import grants
from .contracts import Command, Options, Request
from .reviews import export_basis, reviews_current

TERMINAL = {"cancelled", "completed", "forgotten"}
RUNNING = {"prepared", "active", "approval", "waiting_job"}
UNKNOWN = {"unknown", "stopping", "stop_unconfirmed"}


class Conflict(ValueError):
    pass


def ensure(condition, message="当前状态已变化，请刷新后再试"):
    if not condition:
        raise Conflict(message)


async def policy(db, actor):
    row = await db.get(WorkPolicy, actor)
    return (row.revision, Options.model_validate(row.options)) if row else (0, Options())


async def serialize(db, key):
    await db.execute(
        text("SELECT pg_advisory_xact_lock(hashtextextended(:key,0))"),
        {"key": "work:" + key},
    )


def record(db, w, kind, data=None, *, command=None, activity=None):
    w.cursor += 1
    ev = WorkEvent(
        work_id=w.id,
        seq=w.cursor,
        revision=w.revision,
        kind=kind,
        data=data or {},
        command=command,
        activity_id=activity,
    )
    db.add(ev)
    return ev


def update_progress(w, **values):
    w.progress = {**w.progress, **values}


def route(window):
    return digest(
        [
            window.channel,
            window.visibility,
            window.platform_reference,
            window.platform_account_ref,
            window.trusted_instance_key,
            window.platform_identity,
        ]
    )


async def _owned_private(db, actor, subject, win):
    if (
        not win
        or win.actor_id != actor
        or win.subject_id != subject
        or win.archived
        or win.recovery_owner_subject_id
        or win.visibility not in {"subject_private", "window_private"}
    ):
        return None
    if win.channel != "web":
        from ling.domains.identity.service import IdentityService

        if (
            not win.trusted_instance_key
            or win.contact_unavailable
            or win.onebot_receive_only
            or not await IdentityService(db).owns_private_window(win, subject)
        ):
            return None
    return win


async def private(db, actor, subject, wid):
    win = await db.get(Window, wid, populate_existing=True)
    if not await _owned_private(db, actor, subject, win):
        return None
    privacy = await AwarenessService(db).policy(subject)
    return None if privacy.mode == IsolationMode.sealed else win


async def private_choices(db, actor, subject):
    """Offer only original conversations that a newly registered request can use."""
    if (await AwarenessService(db).policy(subject)).mode == IsolationMode.sealed:
        return []
    rows = await db.scalars(
        select(Window)
        .where(
            Window.actor_id == actor,
            Window.subject_id == subject,
            Window.archived.is_(False),
            Window.recovery_owner_subject_id.is_(None),
            Window.visibility.in_(["subject_private", "window_private"]),
        )
        .order_by(Window.updated_at.desc(), Window.id)
    )
    return [win for win in rows if await _owned_private(db, actor, subject, win)]


async def origin_current(db, w):
    """Can we still identify the original request and its audience?"""
    if w.state == "forgotten":
        return False
    if w.source.get("kind") == "life" and (segment := w.source.get("segment")):
        from ling.domains.schedule_sources import segment_visibility

        if not isinstance(segment, str) or not segment.startswith("segment:") or not await segment_visibility(
            db, actor=w.actor_id, key=segment.removeprefix("segment:"), kind="act",
        ):
            return False
    if w.subject_id and (
        await db.scalar(select(open_purge_exists(w.subject_id)))
        or await db.scalar(
            select(MemoryPurgeTombstone.id)
            .where(
                MemoryPurgeTombstone.subject_id == w.subject_id,
                MemoryPurgeTombstone.requested_at >= w.created_at,
            )
            .limit(1)
        )
    ):
        return False
    if w.window_id:
        win = await private(db, w.actor_id, w.subject_id, w.window_id)
        if not win or route(win) != w.source["route"]:
            return False
        for key, fp in w.source.get("messages", {}).items():
            body = await db.scalar(
                select(Message.text).where(
                    Message.id == key,
                    Message.window_id == w.window_id,
                    Message.role == "user",
                    active_message(),
                    Message.recovery_record_only.is_(False),
                )
            )
            if not body or digest(body) != fp:
                return False
    if w.source.get("job"):
        from ling.domains.work import jobs

        result = await jobs.inspect(db, w)
        if not result or (
            "job_digest" in w.progress and w.progress["job_digest"] != digest(result)
        ):
            return False
    return True


async def current(db, w):
    return await origin_current(db, w) and await sources_current(db, w)


def request_sources(w: WorkRow) -> tuple[str, ...]:
    """Return complete, distinct sources of the current edition after current()."""
    fields: tuple[str, ...] = (w.objective, w.requirements, w.progress.get("material") or "")
    if w.source.get("kind") == "chat" and "material" in w.progress:
        # Chat storage divides a single message across fields. Never join
        # a later answer, a revision or separately authored console fields.
        whole = "".join(fields)
        fingerprints = w.source.get("messages", {}).values()
        if digest(whole) in fingerprints or digest(whole) == w.source.get("trimmed_request"):
            fields = (whole,)
    return tuple(value for value in (*fields, w.progress.get("answer")) if value)


def work_excerpt(item):
    result = {"id": item.item_id, "title": item.topic[:120], "excerpt": item.claim[:500]}
    if item.editable:
        # A withdrawn then re-enabled item is a different grant, even with identical prose.
        result.update(
            origin="owner", source_kind=item.source_kind, revision=item.updated_at.isoformat()
        )
    return result


async def search_observation(db, w, query):
    from ling.domains.knowledge.service import KnowledgeService

    hits = await KnowledgeService(db).search(query, subject_id=w.subject_id, for_work=True)
    return {
        "tool": "search",
        "query": query,
        "items": [work_excerpt(i) for i in hits if not i.expired],
    }


async def valid_knowledge(db, w, refs):
    from ling.domains.knowledge.service import KnowledgeService

    if not refs:
        return {}
    rows = await KnowledgeService(db).work_sources(set(refs), subject_id=w.subject_id)
    return {i.item_id: refs[i.item_id] for i in rows if digest(work_excerpt(i)) == refs[i.item_id]}


async def knowledge_current(db, w, *, refs=None):
    if refs is None:
        refs = w.progress.get("knowledge", {})
    return await valid_knowledge(db, w, refs) == refs


async def export_origin_current(db, w, a):
    origin = a.package.get("ticket", {}).get("origin")
    if not w.window_id:
        return origin == {}
    win = await private(db, w.actor_id, w.subject_id, w.window_id)
    if not win or win.external_tools_paused:
        return False
    privacy = await AwarenessService(db).policy(w.subject_id)
    return origin == {"window": win.external_tools_revision, "privacy": privacy.revision}


async def sources_current(db, w):
    return await knowledge_current(db, w) and await results_current(db, w)


async def refresh_sources(db, w, now, *, on_completed):
    refs = w.progress.get("knowledge", {})
    valid = await valid_knowledge(db, w, refs)
    if valid == refs and await results_current(db, w):
        return False
    if w.state in TERMINAL or w.delivery.get("state") in {
        "sending",
        "sent",
        "unknown",
        "delivered",
    }:
        return False
    from ling.domains.work.jobs import retire
    from ling.domains.work.plan import retained

    keep = await retained(db, w, valid)
    for a in await attempts(db, w):
        await retire(db, w, a, on_completed=on_completed)
        if a.runner not in {"delivery", "self"}:
            # Keep the identity of unresolved effects, never their old material.
            a.package = {
                k: v
                for k, v in a.package.items()
                if k in {"step", "base", "task_digest", "effect", "sent", "domain"}
            }
            a.receipt = {
                k: v
                for k, v in a.receipt.items()
                if k in {"session", "turn", "native", "tokens", "local_stopped"}
            }
    w.revision += 1
    w.epoch += 1
    w.progress = {k: v for k, v in w.progress.items() if k in {"material", "external_blocked"}}
    update_progress(w, observation={"sources_changed": True}, **keep)
    grants.withdraw(w)
    if w.delivery["state"] in {"pending", "queued", "blocked", "failed", "unsupported"}:
        w.delivery = {"mode": w.delivery["mode"], "state": "permission"}
    if w.state not in {"paused", "expired", "negotiation", "budget"}:
        if w.state != "ready" or not w.wake_at or w.wake_at < now:
            w.wake_at = now
        w.state = "ready"
    record(db, w, "sources_changed")
    return True


async def manageable(db, w, subject):
    return (w.subject_id is None or w.subject_id == subject) and await origin_current(db, w)


async def create(
    db,
    actor,
    subject,
    key,
    req: Request,
    *,
    message=None,
    segment=None,
    inspiration=None,
    timezone="UTC",
    now=None,
    controller=None,
):
    now = now or utcnow()
    scope = digest([actor, subject, req.window_id, key])
    await serialize(db, scope)
    fields = req.model_dump(mode="json")
    if req.job_revision is None:
        fields.pop("job_revision")
    if req.goal_revision is None:
        fields.pop("goal_revision")
    if not req.require_job:
        fields.pop("require_job")
    if not req.checks:
        fields.pop("checks")
    if inspiration is not None:
        ensure(segment and not subject and not req.window_id and not message and req.delivery == "none")
        fields["inspiration"] = inspiration
    fp = digest(fields)
    old = await db.scalar(
        select(WorkRow).where(WorkRow.actor_id == actor, WorkRow.request_key == scope)
    )
    if old:
        ensure(
            old.fingerprint == fp and await current(db, old),
            "此请求已处理，不能更改原参数",
        )
        return old
    _, opt = await policy(db, actor)
    ensure(opt.enabled, "持续事项已关闭")
    ensure(not req.deadline or req.deadline > now, "已超过有效期")
    if req.goal_id:
        revision = await db.scalar(
            select(GoalRow.updated_at)
            .where(
                GoalRow.id == req.goal_id,
                GoalRow.actor_id == actor,
                GoalRow.state == "active",
            )
            .with_for_update(read=True)
        )
        ensure(revision, "方向不可用")
        ensure(
            not req.goal_revision or req.goal_revision == revision.astimezone(UTC).isoformat(),
            "方向已更新，请重新选择",
        )
    source = {
        "checks": [item.model_dump() for item in req.checks],
        "kind": "life" if segment else "chat" if message else "owner",
        "segment": segment,
        "goal": req.goal_id,
        "tz": timezone,
        "interval": req.interval_days,
        "series_delivery": req.delivery if req.interval_days and not message else None,
        "missed": req.missed,
        "start": req.due.isoformat() if req.due else None,
    }
    if inspiration is not None:
        source["inspiration"] = inspiration
    if req.window_id:
        win = await private(db, actor, subject, req.window_id)
        ensure(win, "需要有效的本人私聊")
        if message and win.channel == "web" and req.delivery == "none":
            from ling.domains.work.grants import reader

            source["reader"] = await reader(db, subject)
        source.update(
            route=route(win),
            messages={message.id: digest(message.text)} if message else {},
        )
    if req.job:
        from ling.domains.work import jobs

        source["require_job"] = req.require_job

        ensure(subject and not message and not segment and not req.interval_days, "仅限一次性关联")
        if req.job.startswith(("notepad:", "video:", "computer:")):
            grant = await jobs.select_input(
                db, actor, subject, req.window_id, req.job, opt.background_tools,
                revision=req.job_revision, owner=controller,
            )
            ensure(grant, "选定的操作不可用")
            source.update(input_job=req.job, input_grant=grant)
            if req.job_revision is not None:
                source.update(input_revision=req.job_revision, input_owner=controller)
        else:
            job = await jobs.read(db, actor, subject, req.window_id, req.job)
            ensure(job, "作业不可用")
            source.update(job=req.job, grant=job[0])
    objective = req.objective
    if message:
        body = message.text.strip()
        if (objective, req.requirements, req.material) == (body[:800].strip(), body[800:3800], body[3800:]):
            # The objective field normalizes leading/trailing spaces. A space
            # at its internal storage boundary belongs to the source text.
            objective = body[:800]
            if body != message.text:
                source["trimmed_request"] = digest(body)
    w = WorkRow(
        id=new_id("work"),
        actor_id=actor,
        subject_id=subject,
        window_id=req.window_id,
        request_key=scope,
        fingerprint=fp,
        source=source,
        objective=objective,
        requirements=req.requirements,
        wake_at=req.due or now,
        deadline=req.deadline,
        budget=opt.budget,
        created_at=now,
        progress={"material": req.material},
        delivery={
            "mode": req.delivery,
            "state": "none" if req.delivery == "none" else "permission" if message else "pending",
        },
    )
    db.add(w)
    await db.flush()
    ensure(await current(db, w), "来源不可用")
    issued = w.delivery["state"] == "pending"
    event = record(
        db,
        w,
        "created",
        {
            "objective": w.objective,
            "requirements": w.requirements,
            "checks": w.source["checks"],
            "require_job": req.require_job,
            "due": (req.due or now).isoformat(),
            **({"mode": req.delivery, "series": bool(req.interval_days)} if issued else {}),
        },
    )
    if issued:
        await grants.issue(db, w, event)
    return w


def text_evidence(w, body):
    return [
        {**item, "passed": (item["text"] in body) == item["present"]}
        for item in w.source.get("checks", [])
    ]


def satisfies(w, ev):
    return all(item["passed"] for item in text_evidence(w, ev.data["body"]))


def draft_data(ev):
    # Source stamps belong to the verifier, never to an API or model projection.
    return {k: ev.data[k] for k in ("body", "digest", "base", "step") if k in ev.data}


def live_artifact(w, ev, *, cycle=None):
    from ling.domains.work.plan import valid_inputs

    p = cycle or w.progress
    revision = cycle.get("revision", ev.revision) if cycle else w.revision
    if (
        ev.kind != "artifact"
        or not ev.activity_id
        or not isinstance(ev.data.get("body"), str)
        or digest(ev.data["body"]) != ev.data.get("digest")
    ):
        return False
    if ev.revision != revision and (
        ev.revision > revision or p.get("retained", {}).get(str(ev.seq)) != ev.data["digest"]
    ):
        return False
    proof = {"ref": ev.seq, "digest": ev.data["digest"]}
    if step := ev.data.get("step"):
        # Older cycles recorded only the verified head and no step map.
        if cycle and "done" not in p:
            return ev.seq == p.get("ref")
        return p.get("done", {}).get(step) == proof
    if "basis" in ev.data:
        return valid_inputs(
            ev.data["basis"],
            [None, proof],
            p.get("knowledge", {}),
            original=True,
            prior_read=p.get("prior_read"),
        )
    # Earlier planned writes have no step label. Only the retained bindings prove
    # which of those versions still belongs to the current plan.
    if "step" not in ev.data and "plan" in p:
        return proof in p.get("done", {}).values()
    return True


def verification_basis(p):
    # Keep the original proof for editions that did not use an earlier one.
    data = [p.get("done", {}), p.get("reviews", {})]
    if link := p.get("prior_read"):
        data.append(link)
    return digest(data)


async def results_current(db, w, *, cycle=None):
    """Check the current edition and any earlier ones it actually used."""
    from .lineage import predecessors_current

    if not await _edition_current(db, w, cycle=cycle):
        return False
    if "prior_read" not in (cycle or w.progress):
        return True
    return await predecessors_current(db, w, cycle=cycle)


async def _edition_current(db, w, *, cycle=None, evidence=None):
    """Bind every claimed result to the actual saved draft or reviewed answer."""
    from ling.domains.work.observations import observed_drafts
    from ling.domains.work.plan import legacy_inputs, ready, valid_inputs

    p = cycle or w.progress
    if not cycle and p.get("computer_result"):
        from ling.domains.work import jobs

        if not jobs.local_only(w) or not p.get("verification") or p.get("verified"):
            return False
        review = await db.get(WorkEvent, (w.id, p["verification"]), populate_existing=True)
        return bool(
            review and review.kind == "computer_reviewed" and review.revision == w.revision
            and review.data.get("job") == p["computer_result"] == await jobs.proof(db, w, None)
        )
    done = p.get("done", {})
    nodes = {n["name"]: n for n in p.get("plan", [])}
    drafts = {}
    for name, proof in done.items():
        if not cycle and (name not in nodes or not ready(p, nodes[name])):
            return False
        stamp = p.get("evidence_inputs", {}).get(name)
        if stamp is not None and not valid_inputs(
            stamp,
            [name, proof],
            p.get("knowledge", {}),
            original=True,
            prior_read=p.get("prior_read"),
        ):
            return False
        ref = proof.get("ref")
        if isinstance(ref, str):
            continue
        if type(ref) is not int or ref in drafts:
            return False
        drafts[ref] = name
    if (
        not cycle
        and nodes
        and any(not refs <= drafts.keys() for refs in (await legacy_inputs(db, w)).values())
    ):
        return False
    if not await reviews_current(db, w, cycle=cycle):
        return False
    latest = cycle["ref"] if cycle else p.get("latest")
    if not cycle and latest and latest not in drafts and nodes:
        latest = (await progress_view(db, w)).get("latest")
    refs = set(drafts)
    if latest:
        refs.add(latest)
    if not refs:
        return not p.get("verified")
    if evidence is None:
        events = list(
            await db.scalars(
                select(WorkEvent).where(WorkEvent.work_id == w.id, WorkEvent.seq.in_(refs))
            )
        )
        if await observed_drafts(db, w, events) != refs:
            return False
    else:
        if not refs <= evidence.observed or not refs <= evidence.events.keys():
            return False
        events = [evidence.events[ref] for ref in refs]
    for ev in events:
        if not live_artifact(w, ev, cycle=cycle):
            return False
        if (name := drafts.get(ev.seq)) and (
            ev.data.get("step", name) != name or ev.data["digest"] != done[name]["digest"]
        ):
            return False
    verified = cycle["ref"] if cycle else p.get("verified")
    if not verified:
        return True
    if verified != latest:
        return False
    head = next(ev for ev in events if ev.seq == verified)
    revision = cycle.get("revision", head.revision) if cycle else w.revision
    if cycle and (type(revision) is not int or not 0 < revision < w.revision):
        return False
    if p.get("verification") is None:
        if not cycle:
            return True  # Existing active work without an event pointer.
        # The first series checkpoint only held the draft number and source map.
        check = await db.scalar(
            select(WorkEvent)
            .where(
                WorkEvent.work_id == w.id,
                WorkEvent.kind == "verified",
                WorkEvent.revision == revision,
                WorkEvent.seq > verified,
            )
            .order_by(WorkEvent.seq.desc())
            .limit(1)
        )
    elif evidence is not None:
        check = evidence.events.get(p["verification"])
    else:
        check = await db.get(WorkEvent, (w.id, p["verification"]))
    return bool(
        check
        and check.kind == "verified"
        and check.seq > verified
        and check.revision == revision
        and check.data.get("ref") == verified
        and check.data.get("digest") == head.data["digest"]
        and (
            (p.get("verification") is None and "steps" not in check.data)
            or check.data.get("steps") == verification_basis(p)
        )
    )


async def artifact(db, w, seq, *, historical=False):
    # 原稿可能在等待模型或回执时已被撤回，不能用会话缓存证明它仍存在。
    ev = await db.get(WorkEvent, (w.id, seq), populate_existing=True) if seq else None
    if not ev or ev.kind != "artifact":
        return None
    if live_artifact(w, ev):
        from ling.domains.work.observations import observed_drafts

        return ev if await observed_drafts(db, w, [ev]) else None
    if (
        not historical
        or ev.revision >= w.revision
        or digest(ev.data.get("body")) != ev.data.get("digest")
    ):
        return None
    last = w.progress.get("cycle", {})
    if (
        seq != last.get("ref")
        or not await knowledge_current(db, w, refs=last.get("knowledge", {}))
        or not await results_current(db, w, cycle=last)
    ):
        return None
    return ev


async def progress_view(db, w):
    """Recover the visible draft when an older planner deleted its last branch."""
    p = w.progress
    last = p.get("latest")
    if not last or "plan" not in p:
        return p
    refs = [v["ref"] for v in p.get("done", {}).values() if isinstance(v["ref"], int)]
    if last in refs:
        return p
    ev = await db.get(WorkEvent, (w.id, last))
    # A missing record, a corrupt digest or a current-format event is not
    # evidence of that legacy transition. Leave such conflicts for review.
    if (
        not ev
        or ev.revision != w.revision
        or ev.kind != "artifact"
        or "step" in ev.data
        or digest(ev.data.get("body")) != ev.data.get("digest")
    ):
        return p
    retained = max(refs, default=None)
    if retained and not await artifact(db, w, retained):
        return p
    return dict(
        p, latest=retained, verified=None, observation=None, note=None, stalled=0, discrepancies=[]
    )


async def attempts(db, w):
    return list(
        await db.scalars(
            select(WorkAttempt).where(WorkAttempt.work_id == w.id).order_by(WorkAttempt.created_at)
        )
    )


def awaits_child(w, a):
    watched = w.progress.get("waiting_children")
    return (
        w.state == "children"
        and w.epoch == a.epoch
        and w.revision == a.revision
        and (watched is None or a.id in watched)
    )


def interrupt(a):
    if a.state == "active":
        a.state = "stopping"
    elif a.state in {"approval", "prepared", "question", "returned"}:
        a.state = "cancelled"


def reconsider(w, dispatches, now):
    # Invalidate a parent that has already read the revoked answer. Unrelated
    # siblings retain their leases. A waiting parent must also see the change.
    if w.state not in {"thinking", "children"}:
        return
    for a in dispatches:
        if a.id == w.progress.get("attempt") and a.state == "active":
            interrupt(a)
    w.state = "ready"
    w.wake_at = now


async def erase(db, w):
    from ling.domains.work.jobs import retire

    for a in await attempts(db, w):
        await retire(db, w, a, on_completed=None, forget=True)
        a.package = {}
        a.receipt = {}
    w.epoch += 1
    w.objective = w.requirements = ""
    w.state = "forgotten"
    w.source = w.progress = w.delivery = {}
    w.wake_at = None
    await db.execute(delete(WorkEvent).where(WorkEvent.work_id == w.id))


async def forget_subject(db, subject_id, *, window_id=None, turn_id=None):
    # The original private manuscript belongs to the author. Remove just the
    # trial tied to the reader's words, including its pending authorization.
    trials = delete(WorkTrial).where(WorkTrial.subject_id == subject_id)
    if window_id or turn_id:
        messages = select(Message.id)
        if window_id:
            messages = messages.where(Message.window_id == window_id)
        if turn_id:
            messages = messages.where(Message.turn_id == turn_id)
        trials = trials.where(WorkTrial.reply_id.in_(messages) | WorkTrial.invitation_id.in_(messages))
    await db.execute(trials)
    q = select(WorkRow).where(WorkRow.subject_id == subject_id, WorkRow.state != "forgotten")
    if window_id:
        q = q.where(WorkRow.window_id == window_id)
    if turn_id:
        ids = set(await db.scalars(select(Message.id).where(Message.turn_id == turn_id)))
        q = q.where(
            WorkRow.window_id.in_(select(Message.window_id).where(Message.turn_id == turn_id))
        )
    for w in await db.scalars(q.with_for_update()):
        if not turn_id or ids.intersection(w.source.get("messages", {})):
            await erase(db, w)


async def completion_evidence(db, w, ev):
    from ling.domains.work.jobs import proof

    ensure(satisfies(w, ev), "该版本未满足逐字验收条件")
    receipt = await proof(db, w, ev) if w.source.get("require_job") else None
    ensure(not w.source.get("require_job") or receipt, "还没有符合约定的成功作业回执")
    return receipt


async def queue_delivery(db, w, ev, now, *, permit):
    receipt = await completion_evidence(db, w, ev)
    # The chat turn can record a promise. Only an authenticated grant can dispatch.
    if w.delivery["state"] == "permission":
        if w.delivery["mode"] == "deliver":
            w.state = "permission"
        return receipt
    ensure(
        w.delivery["mode"] != "deliver" or w.delivery["state"] == "pending",
        "交付约定尚待核实，不能收尾",
    )
    if w.delivery["state"] != "pending":
        return receipt
    ensure(permit is not None, "急停期间无法安排交付")
    if w.delivery["mode"] == "deliver":
        w.state = "delivering"
    a = WorkAttempt(
        id=new_id("wd"),
        work_id=w.id,
        revision=w.revision,
        epoch=w.epoch,
        runner="delivery",
        state="prepared",
        expires_at=now,
        package={"ref": ev.seq, "digest": ev.data["digest"], "permit": permit, "job": receipt},
    )
    db.add(a)
    w.delivery = {**w.delivery, "state": "queued", "attempt": a.id, "ref": ev.seq}
    return receipt


async def change_delivery(db, w, mode, dispatches, now):
    """A new agreement can release an obligation. It never grants a send."""
    previous = w.delivery["mode"]
    ensure(w.window_id and mode and mode != previous, "请选择新的交付方式")
    ensure(not w.progress.get("computer_result"), "本机验收没有可发送的正文，请先修订事项")
    ensure(
        w.delivery["state"] not in {"sending", "sent", "unknown", "delivered"},
        "需先确认现有交付的结果",
    )
    verified = w.progress.get("verified")
    if verified:
        ev = await artifact(db, w, verified)
        ensure(ev and ev.seq == w.progress.get("latest"), "旧稿已变动，请先重新核对")
        await completion_evidence(db, w, ev)
    for a in dispatches:
        if a.runner == "delivery" and a.id == w.delivery.get("attempt"):
            interrupt(a)
    if w.state == "thinking":
        reconsider(w, dispatches, now)
    grants.withdraw(w)
    w.delivery = {"mode": mode, "state": "none" if mode == "none" else "permission"}
    if verified and w.state in {"completed", "delivering", "negotiation", "receipt", "permission"}:
        w.state = "permission" if mode == "deliver" else "completed"
        w.wake_at = None
    elif w.state in {"negotiation", "permission", "receipt"}:
        w.state = "ready"
        w.wake_at = now
    return {"from": previous, "to": mode}


async def control(
    db,
    w,
    c: Command,
    key,
    *,
    on_completed,
    message=None,
    now=None,
    delivery_permit=None,
    tool_check=None,
    child_check=None,
    controller=None,
):
    """Caller owns the row lock. Chat may propose changes, never issue grants."""
    now = now or utcnow()
    cmd = digest(key)
    body = c.model_dump(mode="json")
    if c.computer is None:
        body.pop("computer")
    if c.require_job is None:
        body.pop("require_job")
    if c.checks is None:
        body.pop("checks")
    if not c.series and c.delivery is None:
        # Preserve idempotency keys written before explicit renegotiation.
        body.pop("series")
        body.pop("delivery")
    fp = digest(body)
    prior = await db.scalar(
        select(WorkEvent).where(WorkEvent.work_id == w.id, WorkEvent.command == cmd)
    )
    if prior:
        ensure(prior.data["fingerprint"] == fp, "重复命令参数不同")
        return
    act = c.action
    ensure(c.checks is None or (act == "revise" and not message))
    selected = None
    if c.computer is not None:
        from ling.domains.work import jobs

        ensure(
            act == "revise" and not message and controller and w.subject_id
            and w.source["kind"] in {"owner", "chat"} and not w.source.get("interval")
            and not w.source.get("job") and not w.progress.get("external_blocked")
            and w.source.get("input_job", "computer:").startswith("computer:"),
            "只能为本人一次性事项明确选择电脑范围，不能替换其他作业",
        )
        _, opt = await policy(db, w.actor_id)
        ref = "computer:" + c.computer.grant_id
        stamp = await jobs.select_input(
            db, w.actor_id, w.subject_id, w.window_id, ref, opt.background_tools,
            revision=c.computer.revision, owner=controller,
        )
        ensure(opt.enabled and stamp, "电脑范围或授权已变化，请重新选择")
        selected = dict(input_job=ref, input_grant=stamp, input_revision=c.computer.revision,
                        input_owner=controller)
    ensure(
        c.require_job is None
        or (act == "revise" and not message and (selected or w.source.get("job") or w.source.get("input_job"))),
        "只能由本人修订已关联的作业要求",
    )
    ensure((act == "change_delivery") == (c.delivery is not None))
    ensure(not c.series or (act == "allow_delivery" and w.source.get("interval")))
    terms = None
    emergency = act in {
        "pause",
        "withdraw",
        "cancel",
        "forget",
        "cancel_notice",
        "revoke_delivery",
        "stop_child",
        "stop_tool",
    }
    ensure(emergency or w.cursor == c.expected)
    if not emergency and act not in {"reconcile", "refresh", "revise"}:
        ensure(await sources_current(db, w), "引用资料已变动，请先重新核对")
    if act == "forget":
        await erase(db, w)
        return
    ensure(
        (
            w.state == "completed"
            and (
                act in {"allow_delivery", "change_delivery"}
                or (act == "cancel" and w.source.get("interval"))
            )
        )
        or w.state not in TERMINAL
        or act in {"cancel_notice", "revoke_delivery", "withdraw", "stop_child", "reconcile"}
    )
    if message:
        ensure(
            act
            in {
                "pause",
                "resume",
                "cancel",
                "reschedule",
                "revise",
                "answer",
                "withdraw",
                "cancel_notice",
                "revoke_delivery",
            }
        )
        if act in {"revise", "answer"}:
            w.source = {
                **w.source,
                "messages": {**w.source["messages"], message.id: digest(message.text)},
            }
    from ling.domains.work.jobs import retire

    dispatches = await attempts(db, w)
    target = next((a for a in dispatches if a.id == c.target), None)
    granted = None
    if act == "refresh":
        ensure(
            await refresh_sources(db, w, now, on_completed=on_completed),
            "当前不能更新材料，请先核对状态",
        )
    elif act in {"approve_tool", "approve_rewrite"}:
        if not target or target.runner != "tool" or target.state != "approval" or not tool_check:
            raise Conflict("调用未在等待授权")
        if target.package.get("domain") == "computer":
            ensure(controller and controller == target.package.get("computer", {}).get("owner"))
        ensure(not message and await tool_check(target, now), "此调用已过期或条件已变化")
        ensure(
            (act == "approve_rewrite") == (target.package.get("rewrite") is True),
            "请核对本次电脑目标与此前的验收记录，再按提示批准"
            if target.package.get("tool") == "computer.perform"
            else "同文曾写入，请确认是否再次写入",
        )
        target.package = {**target.package, "approved": target.package["request"]}
        target.state = "prepared"
        w.wake_at = now
    elif act == "stop_tool":
        if not target or target.runner != "tool":
            raise Conflict("工具调用不存在")
        ensure(
            target.state in RUNNING
            and w.state == "tool"
            and w.progress.get("tool_attempt") == target.id
        )
        await retire(db, w, target, on_completed=on_completed)
        w.state = "ready"
        w.wake_at = now
        update_progress(w, observation={"tool": target.package["tool"], "outcome": target.state})
    elif act in {"approve", "decline", "stop_child"}:
        if not target or target.runner in {"self", "delivery", "tool"}:
            raise Conflict("委派不存在")
        if act == "approve":
            ensure(not w.progress.get("external_blocked"), "已撤回外送")
            ensure(
                child_check and await child_check(target, now), "委派内容或权限已变化，请重新核对"
            )
            granted = target
        if act == "stop_child":
            interrupt(target)
            if w.state != "children" or awaits_child(w, target):
                reconsider(w, dispatches, now)
        else:
            ensure(
                target.state == "approval" and target.epoch == w.epoch and target.expires_at > now
            )
            target.state = "prepared" if act == "approve" else "cancelled"
        if awaits_child(w, target):
            w.state = "ready"
            w.wake_at = now
    elif act == "extend":
        _, opt = await policy(db, w.actor_id)
        w.budget += opt.budget
        if w.state == "budget":
            w.state = "ready"
            w.wake_at = now
    elif act == "reconcile":
        ensure(w.delivery.get("state") in {"unknown", "sent"})
        w.delivery = {**w.delivery, "inspect": True}
    elif act == "change_delivery":
        terms = await change_delivery(db, w, c.delivery, dispatches, now)
    elif act == "revoke_delivery":
        mode, state = w.delivery["mode"], w.delivery["state"]
        ensure(w.window_id and mode != "none", "尚无交付约定")
        grants.withdraw(w)
        if state in {"pending", "queued"}:
            for a in dispatches:
                if a.runner == "delivery" and a.id == w.delivery.get("attempt"):
                    interrupt(a)
            w.delivery = {"mode": mode, "state": "permission"}
            if w.state == "delivering":
                w.state = "permission"
                w.wake_at = None
            if w.state == "thinking":
                reconsider(w, dispatches, now)
        # Once dispatch begins its original attempt must still be reconciled.
    elif act in {"allow_delivery", "cancel_notice"}:
        ensure(
            w.window_id and w.delivery["state"] not in {"sending", "delivered", "sent", "unknown"}
        )
        if act == "allow_delivery":
            ensure(c.text in {"notify", "deliver"})
            ensure(w.delivery["mode"] in {"none", c.text}, "请先协商变更原交付方式")
            ensure(not w.deadline or now < w.deadline, "已超过有效期")
            ensure(
                w.delivery["state"]
                in {"none", "permission", "cancelled", "failed", "blocked", "unsupported"}
            )
            ensure(await current(db, w))
            verified = w.progress.get("verified")
            ev = await artifact(db, w, verified)
            ensure(not verified or (ev and ev.seq == w.progress.get("latest")))
            reconsider(w, dispatches, now)
            if w.source.get("interval"):
                w.source = {**w.source, "series_delivery": c.text if c.series else None}
            w.delivery = {"mode": c.text, "state": "pending"}
            if ev and w.state in {"completed", "permission", "receipt", "negotiation"}:
                await queue_delivery(db, w, ev, now, permit=delivery_permit)
            elif w.state in {"negotiation", "receipt", "permission"}:
                w.state = "ready"
                w.wake_at = now
        else:
            ensure(w.delivery["mode"] != "none")
            if w.state == "thinking":
                reconsider(w, dispatches, now)
            if w.delivery.get("state") == "queued":
                for a in dispatches:
                    if a.id == w.delivery["attempt"]:
                        interrupt(a)
            if w.delivery["mode"] == "deliver" and w.state != "cancelled":
                w.state = "negotiation"
                w.wake_at = None
            if w.source.get("series_delivery") != w.delivery["mode"]:
                grants.withdraw(w)
            w.delivery = {**w.delivery, "state": "cancelled"}
    elif act == "withdraw":
        for a in dispatches:
            if a.runner == "tool" and a.package.get("effect"):
                await retire(db, w, a, on_completed=on_completed)
                if w.state == "tool" and w.progress.get("tool_attempt") == a.id:
                    w.state = "ready"
                    w.wake_at = now
                    update_progress(w, observation={"outcome": a.state, "withdrawn": True})
            elif a.runner not in {"self", "internal", "delivery", "tool"}:
                interrupt(a)
        update_progress(w, external_blocked=True)
        reconsider(w, dispatches, now)
    else:
        if act == "answer":
            ensure(w.state == "input" and c.text and c.target == w.progress.get("question_id"))
        if act == "reschedule":
            ensure(c.due and (not w.deadline or c.due < w.deadline))
        if act in {"resume", "reschedule", "answer"}:
            ensure(
                w.state not in {"negotiation", "receipt", "expired", "delivering", "unknown"}
                and (
                    act == "answer"
                    or (act == "resume" and w.state == "paused")
                    or not w.progress.get("question_id")
                )
                and w.delivery["state"] not in {"sending", "unknown", "sent"}
            )
        for a in dispatches:
            await retire(db, w, a, on_completed=on_completed)
        if act == "revise":
            ensure(c.text and (not c.due or c.due > now))
            ensure(w.delivery["state"] not in {"unknown", "sending", "sent", "delivered"})
            w.revision += 1
            w.requirements = c.text
            if selected:
                w.source = {**w.source, **selected}
            if c.require_job is not None:
                w.source = {**w.source, "require_job": c.require_job}
            if c.checks is not None:
                w.source = {**w.source, "checks": [item.model_dump() for item in c.checks]}
            w.progress = {k: v for k, v in w.progress.items() if k == "external_blocked"}
            w.deadline = c.due or w.deadline
            # New requirements are not permission to send the new edition,
            # even if the same person entered both requests.
            grants.withdraw(w)
            if w.delivery["mode"] != "none" and w.delivery["state"] != "cancelled":
                w.delivery = {"mode": w.delivery["mode"], "state": "permission"}
        if act == "answer":
            update_progress(w, answer=c.text, question_id=None, question=None)
        if act in {"reschedule", "cancel"}:
            update_progress(w, watch=None, goal_stamp=None)
        if act == "pause" and w.state == "goal_changed" and not w.progress.get("watch"):
            update_progress(
                w, watch={"condition": "goal_changed", "stamp": w.progress.get("goal_stamp")}
            )
        w.epoch += 1
        w.state = {"pause": "paused", "cancel": "cancelled"}.get(act, "ready")
        if act == "resume" and w.progress.get("question_id"):
            w.state = "input"
        w.wake_at = (c.due if act == "reschedule" else now) if w.state == "ready" else None
        if act == "resume" and w.progress.get("watch"):
            w.state = w.progress["watch"]["condition"]
            w.wake_at = now
        if w.delivery["state"] == "queued":
            w.delivery = {"mode": w.delivery["mode"], "state": "pending"}
        if w.state == "cancelled":
            grants.withdraw(w)
        if w.state == "cancelled" and w.delivery["state"] in {"pending", "queued", "permission"}:
            w.delivery = {**w.delivery, "state": "cancelled"}
    event = record(
        db,
        w,
        act,
        {
            "fingerprint": fp,
            **(
                {"offer": granted.package["offer_event"], "grant": export_basis(granted)}
                if granted is not None
                else {}
            ),
            "target": c.target,
            "due": c.due.isoformat() if c.due else None,
            "text": c.text if act in {"answer", "revise"} else None,
            "terms": terms,
            "checks": w.source.get("checks", []) if act == "revise" else None,
            "require_job": w.source.get("require_job") if act == "revise" else None,
            "series": c.series,
            "mode": c.text if act == "allow_delivery" else None,
        },
        command=cmd,
    )
    if act == "allow_delivery":
        await grants.issue(db, w, event)
    if granted is not None:
        granted.package = {**granted.package, "grant_event": event.seq}
    if act in {"change_delivery", "cancel_notice"} and w.state == "completed":
        from .plan import repeat

        if repeat(w, now):
            record(db, w, "next_cycle", {"due": w.wake_at.isoformat()})
