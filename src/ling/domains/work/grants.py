"""An approval belongs to the private requester's control account, never its session."""

from sqlalchemy import select

from ling.infra.models import User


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
