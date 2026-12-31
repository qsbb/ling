"""Reconcile native, account-local group originals. Never call the dialogue intake pipeline."""

from __future__ import annotations

import hashlib
import json
from collections import Counter
from collections.abc import Sequence
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from typing import Any, NamedTuple

from sqlalchemy import func, or_, select
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import aliased

from ling.capabilities.channels import connector_for_instance
from ling.contracts.errors import not_found
from ling.contracts.v1 import InteractionEnvelope, Origin
from ling.domains.conversation.group_directory import directory
from ling.domains.conversation.service import ConversationService
from ling.domains.media.chat_video import video_file
from ling.domains.memory.astrbot_import import TOKEN_TTL
from ling.infra import group_identity, group_routing
from ling.infra.models import (
    ActorAccount,
    GroupArrival,
    GroupAssignment,
    GroupIdentity,
    GroupTransfer,
    IdempotencyKey,
    MemoryPurgeTombstone,
    Message,
    MessageAttachment,
    OneBotConnection,
    Window,
    utcnow,
)
from ling.infra.platform_messages import (
    FOCUSED_ACCOUNT_KEY,
    ONEBOT_VIEW_SOURCE_SCOPE,
    PLATFORM_MESSAGE_ID_SCOPE,
    recall_keys,
)
from ling.infra.security import SecretBox, new_id
from ling.kernel import onebot_readiness, qq_verification
from ling.kernel.access import check_access
from ling.kernel.group_transfer import conflict, picked, receiver
from ling.ports.channel import ChannelError
from ling.settings.connector_overrides import current_access_snapshot

HISTORY = "onebot_history"


@dataclass(frozen=True)
class Period:
    start: datetime
    end: datetime
    candidates: int | None

    def binding(self) -> list:
        return [self.start.isoformat(), self.end.isoformat(), self.candidates]


class VideoCard(NamedTuple):
    ordinal: int
    kind: str
    name: str | None
    size: int | None
    file_id: str | None


@dataclass(frozen=True)
class Original:
    native: str
    sender: str
    occurred: datetime
    text: str
    videos: tuple[VideoCard, ...] = ()


def _hash(*content: object) -> str:
    return hashlib.sha256(json.dumps(content, sort_keys=True).encode()).hexdigest()


def _number(value: object, *, signed: bool = False) -> str | None:
    if type(value) not in (str, int):
        return None
    raw = str(value)
    digits = raw.removeprefix("-") if signed else raw
    if (0 < len(digits) <= 32 and digits.isascii() and digits.isdecimal()
            and not digits.startswith("0")):
        return raw
    return None


def originals(
    connector: Any, rows: list[dict], group: str, route: dict, period: Period,
    *, private: bool = False,
) -> tuple[dict[str, Original], Counter]:
    excluded: Counter = Counter()
    found: dict[str, Original] = {}
    conflicts: set[str] = set()
    for raw in rows:
        native = _number(raw.get("message_id"), signed=True)
        sender = _number(raw.get("user_id"))
        supplied = raw.get("sender")
        try:
            occurred = datetime.fromtimestamp(raw["time"], UTC) if type(raw.get("time")) is int else None
        except (OverflowError, OSError, ValueError):
            occurred = None
        if not occurred or not native or not sender:
            excluded["unverified"] += 1
            continue
        if not period.start <= occurred < period.end:
            continue
        matched = (raw.get("message_type") == "private" and not raw.get("group_id") and sender == group
                   and raw.get("sub_type") in (None, "friend", "normal")) if private else (
            str(raw.get("group_id")) == group and raw.get("message_type") == "group"
        )
        if (not matched
                or raw.get("post_type", "message") != "message" or raw.get("anonymous")
                or raw.get("sub_type") in ("anonymous", "notice")
                or str(raw.get("self_id", route["receiver"])) != route["receiver"]
                or (isinstance(supplied, dict) and str(supplied.get("user_id", sender)) != sender)
                or raw.get("recalled") or raw.get("is_recalled") or raw.get("deleted")
                or raw.get("message") is None or qq_verification.instruction(raw) is not None):
            conflicts.add(native)
            continue
        if sender == route["receiver"]:
            excluded["self"] += 1
            continue
        try:
            envelope = connector.normalize_recovery({**raw, "post_type": "message", "self_id": route["receiver"]})
        except (ChannelError, TypeError, ValueError, OverflowError):
            conflicts.add(native)
            continue
        kind = "private" if private else "group"
        if (not isinstance(envelope, InteractionEnvelope)
                or envelope.external_event_id != f"{route['receiver']}:{native}"
                or envelope.window_ref != f"{route['namespace']}:{kind}:{group}" or envelope.account_ref != sender):
            conflicts.add(native)
            continue
        body = envelope.display_text or "".join(
            p.text or "" for p in envelope.parts if p.modality.value == "text"
        )
        if not body.strip():
            excluded["unsupported"] += 1
            continue
        # Keep only an on-demand handle. Never include signed URLs in a preview or archive.
        videos = tuple(
            VideoCard(i, a.kind, a.display_name, a.size_bytes, a.file_id if a.kind == "file" else None)
            for i, a in enumerate(envelope.attachments)
            if not private and a.segment_type == a.kind
            and (a.kind == "video" or (video_file(a.kind, a.display_name) and a.file_id and not a.is_dir))
        )
        item = Original(native, sender, occurred, body, videos)
        if native in found and found[native] != item:
            conflicts.add(native)
        found[native] = item
    for key in conflicts:
        found.pop(key, None)
    excluded["unverified"] += len(conflicts)
    return found, excluded


async def _scope(db, app, user, gid, instance, *, edit=False):
    group, entries = await directory(db, subject=user.subject_id, actor=app.state.settings.actor_id,
                                     group_id=gid, edit=edit)
    entry = picked(entries, instance)
    if (group.namespace != "qq" or group.ended_at or not entry
            or entry.window.channel != "onebot" or entry.source.from_sequence != 0):
        raise not_found("未找到可按原件核对的完整群来源")
    route = await receiver(db, app, user.subject_id, instance, entry, group)
    if route["dedicated"]:
        raise conflict("专用群接收只允许在原接收档案内核对")
    key = [user.id, user.subject_id, group.actor_id, gid, group.revision, entry.source.id,
           entry.window.id, instance, route["generation"], route["receiver"], route["namespace"], route["connection"]]
    return group, route, _hash(key)


async def _cutoff(db: AsyncSession, route: dict, group: GroupIdentity) -> datetime | None:
    active = await db.scalar(select(GroupAssignment).where(
        GroupAssignment.group_id == group.id, GroupAssignment.ended_at.is_(None),
    ))
    boundary = active.receivers.get("boundary") if active else None
    if boundary:
        # A second-resolution platform time straddling handoff is ambiguous.
        return datetime.fromisoformat(boundary).replace(microsecond=0)
    # For an upgraded installation without handoff, use the first confirmed arrival.
    # A later gap requires separate connection evidence.
    first = await db.scalar(select(func.min(GroupArrival.received_at)).where(
        GroupArrival.window_id == route["window"], GroupArrival.reason != "history",
        GroupArrival.native_id.is_not(None),
    ))
    native = aliased(IdempotencyKey)
    legacy = await db.scalar(select(func.min(
        func.coalesce(Message.platform_received_at, Message.created_at),
    )).join(IdempotencyKey, IdempotencyKey.key == Message.id).join(native, native.key == Message.id).where(
        native.scope == PLATFORM_MESSAGE_ID_SCOPE, native.result_ref != "",
        native.result_ref == func.split_part(IdempotencyKey.result_ref, ":", 2),
        Message.window_id == route["window"], Message.recovery_record_only.is_(False), Message.role == "user",
        IdempotencyKey.scope == ONEBOT_VIEW_SOURCE_SCOPE,
        func.split_part(IdempotencyKey.result_ref, ":", 1) == route["receiver"],
    ))
    times = [t for t in (first, legacy) if t]
    return min(times).replace(microsecond=0) if times else None


async def disconnects(
    db: AsyncSession, actor: str, route: dict, since: datetime, until: datetime,
) -> list[tuple[datetime, datetime]]:
    """Only gaps between two verified sessions of the same login qualify for archival."""
    links = await db.scalars(select(OneBotConnection).where(
        OneBotConnection.actor_id == actor, OneBotConnection.instance_id == route["instance"],
        OneBotConnection.opened_at <= utcnow(),
    ).order_by(OneBotConnection.opened_at))
    result: list[tuple[datetime, datetime]] = []
    prior = None
    busy_until = datetime.min.replace(tzinfo=UTC)
    for right in links:
        left, prior = prior, right
        if not left:
            continue
        busy_until = max(busy_until, left.closed_at or utcnow())
        if (not left.closed_at or not left.verified_at or not right.verified_at
                or left.receiver != right.receiver or left.receiver != route["receiver"]
                or left.generation != right.generation or right.generation != route["generation"]
                or left.verified_at > left.closed_at or left.closed_at < busy_until
                or left.closed_at >= right.opened_at or right.opened_at <= since or left.closed_at >= until):
            continue
        # Exclude seconds that may contain an actual delivery on either connection.
        start = left.closed_at.replace(microsecond=0) + timedelta(seconds=1)
        end = right.opened_at.replace(microsecond=0)
        if start < end:
            result.append((start, end))
    return result


async def classify(
    db: AsyncSession, settings: Any, group: GroupIdentity | None, route: dict, owner: str, period: Period,
    items: dict[str, Original], counts: Counter, cutoff: datetime | None,
    gaps: Sequence[tuple[datetime, datetime]] = (),
) -> tuple[list[Original], dict[str, str]]:
    """One set of ACL/receipt queries for an entire native history page."""
    native_ids = set(items)
    namespace, account = route["namespace"], route["receiver"]
    event_scope = "connector:onebot:" + route["instance"]
    reference = f"{namespace}:group:{group.external_id}" if group else f"{namespace}:private:{route['peer']}"
    event_keys = {f"{account}:{key}": key for key in native_ids}
    markers = {stamp: key for key in native_ids for stamp in recall_keys(
        f"{namespace}:recall:{key}", account, reference,
    )}
    claimed = set(await db.scalars(select(IdempotencyKey.key).where(
        IdempotencyKey.scope == event_scope, IdempotencyKey.key.in_(event_keys.keys()),
    )))
    recalled = {markers[key] for key in await db.scalars(select(IdempotencyKey.key).where(
        IdempotencyKey.scope == event_scope + ":recall", IdempotencyKey.key.in_(markers.keys()),
    ))}
    existing: dict[str, str] = {}
    rows = await db.execute(select(IdempotencyKey.result_ref, Message).join(
        Message, Message.id == IdempotencyKey.key,
    ).where(
        IdempotencyKey.scope == PLATFORM_MESSAGE_ID_SCOPE, IdempotencyKey.result_ref.in_(native_ids),
        Message.window_id == route["window"],
    ))
    for key, msg in rows:
        if key:
            if msg.recalled_at or msg.retracted_at or msg.memory_hidden_at:
                recalled.add(key)
            else:
                existing[key] = ("archived" if msg.handled_reason == HISTORY else
                                 "late" if (msg.platform_received_at or msg.created_at) >= period.end else "received")
    arrivals = await db.scalars(select(GroupArrival).where(
        GroupArrival.window_id == route["window"], GroupArrival.native_id.in_(native_ids),
    ))
    for row in arrivals:
        if row.native_id:
            if row.recalled_at:
                recalled.add(row.native_id)
            existing.setdefault(row.native_id, "handled")
    people = {it.sender for it in items.values()}
    purges = {key: stamp for key, stamp in await db.execute(
        select(ActorAccount.external_account_id, func.max(MemoryPurgeTombstone.requested_at))
        .join(MemoryPurgeTombstone, MemoryPurgeTombstone.subject_id == ActorAccount.subject_id)
        .where(ActorAccount.external_account_id.in_(people), or_(
            ActorAccount.connector_instance == namespace, ActorAccount.connector_instance.in_(
                select(func.split_part(Window.connector_window_ref, ":", 1)).where(
                    Window.actor_id == settings.actor_id, Window.channel == "onebot",
                    Window.connector_window_ref.is_not(None),
                )
            ),
        )).group_by(ActorAccount.external_account_id)
    )}
    policy = await current_access_snapshot(db, settings=settings)
    before = group_identity.forget_before(group, owner) if group else None
    eligible: list[Original] = []
    states: dict[str, str] = {}
    for key, it in sorted(items.items(), key=lambda pair: (pair[1].occurred, pair[0])):
        if not check_access(it.sender, mode=policy.mode, allow_list=policy.allow_list,
                            group_id=group.external_id if group else None, allow_groups=policy.allow_groups).observable:
            state = "restricted"
        elif key in recalled:
            state = "withdrawn"
        elif ((before and it.occurred <= before)
              or (it.sender in purges and it.occurred <= purges[it.sender])):
            state = "forgotten"
        elif key in existing:
            state = existing[key]
        elif f"{account}:{key}" in claimed:
            state = "handled"
        elif (not cutoff or it.occurred >= cutoff) and not any(start <= it.occurred < end for start, end in gaps):
            state = "live_range"
        else:
            eligible.append(it)
            state = "missing"
        counts[state] += 1
        states[key] = state
    return eligible, states


async def _save(db: AsyncSession, group: GroupIdentity, route: dict, selected: list[Original]) -> None:
    if not selected:
        return
    assigned = await db.scalar(select(GroupAssignment).where(
        GroupAssignment.group_id == group.id, GroupAssignment.ended_at.is_(None),
    ))
    if not assigned:
        # Upgraded accounts may have only legacy receipt evidence. An already
        # closed interval preserves the provenance without enabling participation.
        stamp = utcnow()
        assigned = GroupAssignment(
            id=new_id("gassign"), group_id=group.id, primary_window=None,
            started_at=stamp, ended_at=stamp, fingerprint=_hash("archived", group.id, route["window"]),
            receivers={"routes": {}, "boundary": None},
        )
        db.add(assigned)
        await db.flush()
    owner = await db.get_one(Window, route["window"], with_for_update={"key_share": True}, populate_existing=True)
    prior_time = owner.last_message_at
    people = {key: subject for key, subject in await db.execute(select(
        ActorAccount.external_account_id, ActorAccount.subject_id,
    ).where(ActorAccount.connector_instance == route["namespace"], ActorAccount.revoked_at.is_(None),
            ActorAccount.external_account_id.in_({it.sender for it in selected})))}
    obtained = utcnow()
    conversation = ConversationService(db, actor_id=group.actor_id)
    for it in selected:
        message = await conversation.add_message(
            owner.id, role="user", text=it.text, origin=Origin.verified_source,
            handled_as="ignored", handled_reason=HISTORY, sender_subject_id=people.get(it.sender),
        )
        row = await db.get_one(Message, message.message_id)
        row.recovery_record_only = True
        row.platform_event_at, row.platform_received_at = it.occurred, obtained
        for clip in it.videos:
            db.add(MessageAttachment(
                id=new_id("att"), message_id=row.id, actor_id=group.actor_id, window_id=owner.id,
                ordinal=clip.ordinal, kind=clip.kind, display_name=clip.name, size_bytes=clip.size,
                platform_ref={"instance": route["namespace"], "receiver": route["receiver"],
                              "segment_type": clip.kind, "file_id": clip.file_id, "history_lookup": True},
            ))
        # Use the same per-recipient native key as a late arrival. There is no
        # participant claim, and no cross-account inference or mark-as-read.
        key = group_routing.event_id(owner.id, f"{route['receiver']}:{it.native}")
        db.add(GroupArrival(
            id=key, window_id=owner.id, group_id=group.id, assignment_id=assigned.id, message_id=row.id,
            receiver=route["receiver"], generation=route["generation"], native_id=it.native,
            admitted=False, reason="history", occurred_at=it.occurred, received_at=obtained,
        ))
        for scope, value in ((PLATFORM_MESSAGE_ID_SCOPE, it.native), (FOCUSED_ACCOUNT_KEY, it.sender)):
            db.add(IdempotencyKey(id=new_id("idem"), key=row.id, scope=scope, result_ref=value))
    owner.last_message_at = max(prior_time or selected[-1].occurred, selected[-1].occurred)
    await db.flush()


def _proof(box: SecretBox, it: Original) -> str:
    return box.onebot_source_label(json.dumps([it.native, it.sender, it.occurred.isoformat(), it.text, it.videos]).encode())


def _open(box: SecretBox, token: str, binding: str) -> dict:
    try:
        proof = json.loads(box.decrypt(token))
        if (proof["purpose"] == "onebot-group-history" and proof["scope"] == binding
                and datetime.fromisoformat(proof["until"]) > utcnow()):
            return proof
    except Exception:
        pass
    raise conflict("核对单已失效，请重新核对本群和时间段")


async def reconcile(
    db: AsyncSession, app: Any, user: Any, gid: str, instance: str, period: Period,
    *, action: str = "preview", token: str = "", refresh: Any = None, preview_window: str | None = None,
) -> dict:
    settings = app.state.settings
    if period.end > utcnow() or period.end <= period.start:
        raise conflict("请填写已经结束的时间段")
    key = _hash("history", user.id, gid, instance, period.binding(), action, token)
    if action != "preview" and (previous := await db.get(GroupTransfer, key)):
        await _scope(db, app, user, gid, instance)
        return previous.outcome
    box = SecretBox(settings)
    group, route, version = await _scope(db, app, user, gid, instance)
    if preview_window and route["window"] != preview_window:
        raise conflict("群来源已变化，请在当前接收账号的原窗口核对")
    binding = _hash("history", version, period.binding())
    proof = _open(box, token, binding) if action != "preview" else None
    number = group.external_id
    rows: list[dict] = []
    coverage = "unavailable"
    connector = connector_for_instance(app, "onebot", instance)
    reader = getattr(connector, "group_archive", None)
    info: dict[str, Original] = {}
    counts: Counter = Counter()
    await db.commit()
    if action != "record" and route["available"] and callable(reader):
        start = await onebot_readiness.probe(app, instance, number, worker=False)
        if start["login"] and start["receiver"] == route["receiver"]:
            rows, coverage = await reader(number, int(period.start.timestamp()))
            end = await onebot_readiness.probe(app, instance, number, worker=False)
            if (not end["login"] or connector_for_instance(app, "onebot", instance) is not connector
                    or any(end[k] != start[k] for k in ("connection", "generation", "namespace", "receiver"))):
                raise conflict("读取期间登录或连接发生变化，请重新核对")
            info, counts = originals(connector, rows, number, route, period)
    if refresh:
        actor = user.id
        db.expire_all()
        user = await refresh()
        if actor != user.id or user.role != "owner":
            raise not_found("未找到此群")
    group, route, current = await _scope(db, app, user, gid, instance, edit=action != "preview")
    if action != "preview" and (previous := await db.get(GroupTransfer, key, populate_existing=True)):
        return previous.outcome
    if current != version:
        raise conflict()
    # Keep the native-ID / legacy-recall IN lists below the PG bind limit
    # even when the provider's cursor spans many small messages.
    candidates = []
    display: list[Original] = []
    cutoff = await _cutoff(db, route, group)
    gaps = await disconnects(db, group.actor_id, route, period.start, period.end)
    ordered = list(info)
    for start_at in range(0, len(ordered), 2000):
        chunk = {mid: info[mid] for mid in ordered[start_at:start_at + 2000]}
        batch, states = await classify(db, settings, group, route, user.subject_id, period, chunk, counts, cutoff, gaps)
        if preview_window:
            display.extend(chunk[key] for key, state in states.items() if state in {"missing", "live_range"})
        candidates.extend(batch)
    candidates.sort(key=lambda it: (it.occurred, it.native))
    totals = (await db.execute(select(
        func.count(GroupArrival.id), func.count().filter(GroupArrival.received_at >= period.end),
        func.count().filter(GroupArrival.reason == "history"),
    ).where(
        GroupArrival.window_id == route["window"], GroupArrival.group_id == gid,
        GroupArrival.occurred_at >= period.start, GroupArrival.occurred_at < period.end,
        GroupArrival.recalled_at.is_(None),
    ))).one()
    result: dict[str, Any] = {
        "group": gid, "number": number, "instance": instance, "receiver": route["receiver"],
        "period": period.binding(), "cutoff": cutoff.isoformat() if cutoff else None,
        "disconnects": [[start.isoformat(), end.isoformat()] for start, end in gaps],
        "coverage": coverage, "native": len(info), "counts": dict(counts),
        "local": {"stored": totals[0], "late": totals[1] - totals[2], "archived": totals[2]},
        "eligible": len(candidates), "added": 0,
    }
    if action == "preview":
        if preview_window:
            result["messages"] = history_messages(display, {it.native for it in candidates})
        until = (utcnow() + TOKEN_TTL).isoformat()
        manifest = {
            "purpose": "onebot-group-history", "scope": binding, "until": until,
            "approved": {it.native: _proof(box, it) for it in candidates}, "coverage": coverage,
        }
        result.update(token=box.encrypt(json.dumps(manifest)), expires=until)
        return result

    if not proof or datetime.fromisoformat(proof["until"]) <= utcnow():
        raise conflict()
    if action == "archive":
        approved = proof["approved"]
        if not approved or any(key not in info or _proof(box, info[key]) != digest for key, digest in approved.items()):
            raise conflict("原件不再相同或原接入不可用，请重新核对")
        selected = [it for it in candidates if it.native in approved]
        await _save(db, group, route, selected)
        result["added"] = len(selected)
        result["skipped"] = len(approved) - len(selected)
    else:
        result["coverage"] = proof["coverage"]
    result["receipt"] = key
    result["state"] = "archived" if action == "archive" else "recorded"
    db.add(GroupTransfer(
        id=key, group_id=gid, user_id=user.id, action=action, at=utcnow(), outcome=result,
    ))
    await db.flush()
    return result


def history_messages(items: list[Original], eligible: set[str]) -> list[dict]:
    return [{"at": it.occurred.isoformat(), "sender": it.sender, "text": it.text, "archivable": it.native in eligible}
            for it in sorted(items, key=lambda it: (it.occurred, it.native))]
