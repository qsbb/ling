"""Short-lived, same-process observations of QQ forwards actually opened in a private chat."""

from collections import OrderedDict
from dataclasses import dataclass, field
from time import monotonic

from sqlalchemy.ext.asyncio import AsyncSession

from ling.infra.models import MessageAttachment, Window
from ling.infra.platform_window import split_window_ref
from ling.kernel.quote_resolver import _authorized, _visible

_TTL = 30 * 60
_MAX_WINDOWS = 64
_MAX_CHARS = 16_000


@dataclass(frozen=True)
class OpenedForward:
    receiver: str
    instance: str
    message_id: str
    attachment_id: str
    turn_id: str | None
    expires_at: float
    body: str = field(repr=False)


_recent: OrderedDict[tuple[str, str], OpenedForward] = OrderedDict()


def _expire(now: float) -> None:
    while _recent and next(iter(_recent.values())).expires_at <= now:
        _recent.popitem(last=False)


def remember_opened_forward(
    *, actor_id: str, window_id: str, receiver: str, instance: str,
    message_id: str, attachment_id: str, body: str, turn_id: str | None = None,
) -> None:
    """Remember only the bounded excerpt exposed to the model. Never write it to storage."""
    if not (actor_id and window_id and receiver and instance and message_id and attachment_id and body.strip()):
        return
    now = monotonic()
    _expire(now)
    if len(body) > _MAX_CHARS:
        body = body[:_MAX_CHARS] + "\n…（本轮暂存只保留这一段）"
    key = actor_id, window_id
    _recent[key] = OpenedForward(receiver, instance, message_id, attachment_id, turn_id, now + _TTL, body)
    _recent.move_to_end(key)
    if len(_recent) > _MAX_WINDOWS:
        _recent.popitem(last=False)


async def recent_opened_forward(
    session: AsyncSession, *, window: Window, subject_id: str,
    history_message_ids: set[str], history_turn_ids: set[str],
) -> OpenedForward | None:
    _expire(monotonic())
    key = window.actor_id, window.id
    entry = _recent.get(key)
    if entry is None or (
        entry.message_id not in history_message_ids and entry.turn_id not in history_turn_ids
    ):
        return None
    parts = split_window_ref(window.platform_reference)
    if (
        window.channel != "onebot" or window.visibility != "subject_private"
        or window.subject_id != subject_id or window.archived or window.contact_unavailable
        or window.platform_account_ref != entry.receiver
        or not parts or parts[0] != entry.instance or parts[1] != "private"
    ):
        return None
    source = await _visible(session, entry.message_id, window)
    attachment = await session.get(MessageAttachment, entry.attachment_id, populate_existing=True)
    if (
        source is None or source.role != "user" or source.sender_subject_id != subject_id
        or attachment is None or attachment.kind != "forward"
        or attachment.message_id != source.id or attachment.window_id != window.id
        or attachment.actor_id != window.actor_id
        or attachment.platform_ref.get("receiver") != entry.receiver
        or attachment.platform_ref.get("instance") != entry.instance
        or not await _authorized(session, source.sender_subject_id, window.subject_id)
    ):
        return None
    # Don't use a superseded or expired observation if the validation yielded.
    if _recent.get(key) is not entry or entry.expires_at <= monotonic():
        return None
    return entry
