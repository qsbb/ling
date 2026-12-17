"""An approval belongs to the private requester's control account, never its session."""

from sqlalchemy import select

from ling.infra.models import User, WorkEvent


async def reader(db, subject, uid=None):
    """Reading one's own saved commission never authorizes sending or managing it."""
    from .service import digest

    identities = (await db.execute(select(User.id, User.updated_at).where(
        User.subject_id == subject, User.disabled.is_(False), User.must_change_password.is_(False)
    ))).all()
    if len(identities) != 1 or (uid and identities[0].id != uid):
        return None
    return digest([subject, identities[0].id, identities[0].updated_at.isoformat()])


async def principal(db, subject):
    """An account revision changes on suspension, reassignment or credential change.

    A role's personal work has no requester. It is controlled by the current
    owners. A private request requires a controller of that exact identity.
    Never bind to a browser cookie: normal logout is not a withdrawal.
    """
    from .service import digest

    q = select(User.id, User.subject_id, User.updated_at).where(
        User.role == "owner", User.disabled.is_(False), User.must_change_password.is_(False)
    )
    if subject is not None:
        q = q.where(User.subject_id == subject)
    current = [
        (key, who, stamp.isoformat()) for key, who, stamp in await db.execute(q.order_by(User.id))
    ]
    return digest(current) if current else None


def withdraw(w):
    """Remove future permission. Receipts for an already issued send stay independent."""
    w.source = {**w.source, "delivery_event": None, "series_delivery": None}


def _basis(w, event, authority):
    from datetime import UTC

    from .service import digest

    # A recurring authorization covers later issues of the same terms only.
    # Operational fields (cursor, attention, attempts) legitimately change.
    return digest(
        [
            w.actor_id,
            w.subject_id,
            w.window_id,
            w.id,
            w.request_key,
            w.fingerprint,
            w.objective,
            w.requirements,
            w.deadline.astimezone(UTC).isoformat() if w.deadline else None,
            {
                k: w.source.get(k)
                for k in (
                    "route",
                    "kind",
                    "interval",
                    "start",
                    "tz",
                    "missed",
                    "checks",
                    "job",
                    "input_job",
                    "require_job",
                    "series_delivery",
                )
            },
            w.delivery["mode"],
            authority,
            event.seq,
            event.kind,
            event.command,
            event.revision,
            event.data.get("mode"),
            event.data.get("series"),
            event.data.get("fingerprint"),
        ]
    )


async def issue(db, w, event):
    """Bind an owner's order or separate consent to its own immutable event."""
    from .service import ensure

    authority = await principal(db, w.subject_id)
    ensure(w.window_id and w.subject_id and authority, "当前私聊无法授权后台发送")
    w.source = {**w.source, "delivery_event": event.seq}
    event.data = {**event.data, "delivery_basis": _basis(w, event, authority)}


async def permission(db, w):
    """Verify a grant independently of the queue state and the delivery receipt."""
    seq = w.source.get("delivery_event")
    mode = w.delivery.get("mode")
    if (
        type(seq) is not int
        or mode not in {"notify", "deliver"}
        or not w.subject_id
        or not w.window_id
    ):
        return None
    event = await db.get(WorkEvent, (w.id, seq))
    if not event or event.revision > w.revision or event.data.get("mode") != mode:
        return None
    series = bool(w.source.get("interval") and w.source.get("series_delivery") == mode)
    if event.data.get("series") is not series or (not series and event.revision != w.revision):
        return None
    if event.kind == "created":
        if w.source.get("kind") != "owner" or event.command is not None:
            return None
    elif event.kind != "allow_delivery" or not event.command:
        return None
    authority = await principal(db, w.subject_id)
    if not authority or event.data.get("delivery_basis") != _basis(w, event, authority):
        return None
    return {
        "event": seq,
        "at": event.at,
        "revision": event.revision,
        "mode": mode,
        "series": series,
    }


async def view(db, w):
    """Only the effective scope and approved version may enter a model request."""
    if w.delivery["state"] not in {"pending", "queued", "sending"}:
        return None
    approval = await permission(db, w)
    if not approval:
        return None
    return {"scope": "series" if approval["series"] else "once", "revision": approval["revision"]}
