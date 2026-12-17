"""Separate an accepted observation from the lease used to obtain it."""

from ling.infra.models import WorkAttempt, WorkEvent


def export_basis(a):
    """A proposal binds one recipient and the complete payload, not a mutable draft ID."""
    from ling.domains.work.service import digest

    transient = {"calls", "response_event", "offer_event", "grant_event"}
    payload = {k: v for k, v in a.package.items() if k not in transient}
    return digest([a.work_id, a.id, a.runner, a.revision, a.epoch, payload])


async def export_current(db, w, a):
    """The owner must approve the same offer that the worker received."""
    p = a.package
    seq = p.get("offer_event")
    if a.work_id != w.id or type(seq) is not int:
        return False
    offer = await db.get(WorkEvent, (w.id, seq))
    basis = export_basis(a)
    if (
        not offer
        or offer.kind != "delegate"
        or offer.revision != a.revision
        or offer.data.get("target") != a.id
        or offer.data.get("runner") != a.runner
        or offer.data.get("basis") != basis
    ):
        return False
    # The execution lease replaces the original deadline only after reservation.
    if a.state in {"approval", "prepared"} and (
        p.get("calls") != 0 or p.get("offer_until") != a.expires_at.timestamp()
    ):
        return False
    if a.state == "approval":
        return "grant_event" not in p
    grant_seq = p.get("grant_event")
    if type(grant_seq) is not int or grant_seq <= seq:
        return False
    grant = await db.get(WorkEvent, (w.id, grant_seq))
    return bool(
        grant
        and grant.kind == "approve"
        and grant.command
        and grant.revision == a.revision
        and grant.data.get("target") == a.id
        and grant.data.get("offer") == seq
        and grant.data.get("grant") == basis
    )


def output_proof(a):
    """The complete native reply before the parent can add a review."""
    from ling.domains.work.service import digest

    receipt = {k: v for k, v in a.receipt.items() if k != "review"}
    return digest([a.work_id, a.id, a.revision, a.runner, receipt])


def review_basis(a):
    """What the parent reviewed. A later lease does not change this observation."""
    from ling.domains.work.service import digest

    return digest([a.work_id, a.id, a.runner, a.revision, a.package, a.receipt])


def exchange_basis(a, history):
    from ling.domains.work.service import digest

    p = a.package
    return digest(
        [a.work_id, a.id, a.revision, p.get("task"), p.get("ref"), p.get("base"), history]
    )


async def exchanges_current(db, w, a):
    """Every assistant response and parent turn must still match the conversation."""
    from ling.domains.work.service import digest

    p = a.package
    if "exchanges" not in p and "exchange_event" not in p:
        return True
    history = p.get("exchanges")
    if a.runner != "internal" or not history or not isinstance(history, list):
        return False
    previous = None
    for index, pair in enumerate(history):
        if not isinstance(pair, dict) or pair.get("kind") not in ("reply", "follow_up"):
            return False
        reply_to, seq = pair.get("reply_to"), pair.get("seq")
        if (
            type(reply_to) is not int
            or type(seq) is not int
            or not (previous or 0) < reply_to < seq
        ):
            return False
        answer = await db.get(WorkEvent, (w.id, reply_to))
        instruction = await db.get(WorkEvent, (w.id, seq))
        if (
            not answer
            or answer.kind != "child"
            or answer.revision != a.revision
            or answer.data.get("target") != a.id
            or answer.data.get("exchange") != previous
            or answer.data.get("state") != ("question" if pair["kind"] == "reply" else "returned")
            or answer.data.get("digest") != digest(pair.get("prior"))
            or not instruction
            or instruction.revision != a.revision
            or instruction.kind != pair["kind"]
            or instruction.data.get("target") != a.id
            or instruction.data.get("basis") != exchange_basis(a, history[: index + 1])
        ):
            return False
        previous = seq
    return p.get("exchange_event") == previous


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
        and (
            ev.data.get("output_proof") == output_proof(a)
            if "return_format" in a.package
            or "output_proof" in ev.data
            or "output_kind" in a.receipt
            or "assistant_reply" in a.receipt
            else True
        )
        and ev.data.get("exchange") == a.package.get("exchange_event")
        and await exchanges_current(db, w, a)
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
    # Older accepted observations are already sealed by the review event above.
    # Unapproved or unfinished legacy offers can never be launched using that exception.
    if {
        "offer_event",
        "grant_event",
        "offer_until",
    } & a.package.keys() and not await export_current(db, w, a):
        return False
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
    p = cycle or w.progress
    refs = p.get("reviews", {})
    for name, proof in p.get("done", {}).items():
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
