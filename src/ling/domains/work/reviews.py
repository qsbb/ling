"""Separate an accepted observation from the lease used to obtain it."""

from ling.infra.models import WorkAttempt, WorkEvent


def review_basis(a):
    """What the parent reviewed. A later lease does not change this observation."""
    from ling.domains.work.service import digest

    return digest([a.work_id, a.id, a.runner, a.revision, a.package, a.receipt])


async def original_report(db, w, a):
    """Check the observation as received, including before a reviewer ever sees it."""
    from ling.domains.work.service import digest

    seq = a.package.get("response_event")
    if (
        type(seq) is not int
        or a.work_id != w.id
        or not isinstance(a.receipt.get("report"), str)
        or a.receipt.get("digest") != digest(a.receipt["report"])
    ):
        return False
    ev = await db.get(WorkEvent, (w.id, seq))
    return bool(
        ev
        and ev.kind == "child"
        and ev.revision == a.revision
        and ev.data.get("target") == a.id
        and ev.data.get("state") == ("question" if a.state == "question" else "returned")
        and ev.data.get("digest") == a.receipt["digest"]
    )


async def review_current(db, w, a, *, cycle=None):
    from ling.domains.work.plan import matches
    from ling.domains.work.service import export_origin_current, live_artifact, policy

    evidence = cycle if cycle is not None else w.progress
    seq = evidence.get("reviews", {}).get(a.id)
    if (
        type(seq) is not int
        or a.work_id != w.id
        or a.state != "accepted"
        or a.runner in {"tool", "self", "delivery"}
        or a.revision != (cycle.get("revision") if cycle else w.revision)
        or not a.receipt.get("review")
        or not await original_report(db, w, a)
        or a.package.get("superseded")
        or (not cycle and not matches(w, a))
    ):
        return False
    event = await db.get(WorkEvent, (w.id, seq))
    if (
        not event
        or event.kind != "review"
        or event.revision != a.revision
        or event.data.get("state") != "accepted"
        or event.data.get("target") != a.id
        or event.data.get("basis") != review_basis(a)
    ):
        return False
    if ref := a.package.get("ref"):
        raw = await db.get(WorkEvent, (w.id, ref))
        if (
            not raw
            or raw.kind != "artifact"
            or raw.data.get("digest") != a.package.get("base")
            or raw.data.get("body") != a.package.get("input")
            or (not cycle and not live_artifact(w, raw))
        ):
            return False
    if a.runner == "internal":
        return True
    # A review can survive a pause, but not withdrawal of this export grant.
    rev, opt = await policy(db, w.actor_id)
    if (
        w.progress.get("external_blocked")
        or not opt.enabled
        or a.runner not in opt.runners
        or rev != a.package.get("policy")
    ):
        return False
    return await export_origin_current(db, w, a)


async def reviews_current(db, w, *, cycle=None):
    refs = (cycle or w.progress).get("reviews", {})
    if not cycle:
        for name, proof in w.progress.get("done", {}).items():
            if not isinstance(proof["ref"], str):
                continue
            source = await db.get(WorkAttempt, proof["ref"]) if proof["ref"] in refs else None
            if (
                not source
                or source.package.get("step") != name
                or source.receipt.get("digest") != proof["digest"]
            ):
                return False
    for key in refs:
        a = await db.get(WorkAttempt, key)
        if not a or not await review_current(db, w, a, cycle=cycle):
            return False
    return True
