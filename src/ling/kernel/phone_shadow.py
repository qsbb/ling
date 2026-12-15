"""Read-only second opinion: observing simulated phone behavior never touches live attention.

Only coarse, allowlisted notification labels may cross the model boundary. The local
claim table stores a bounded verdict, not inputs, external identifiers or real actions.
"""
from __future__ import annotations

import asyncio
import hashlib
import json
import logging
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from typing import TYPE_CHECKING, Literal

from sqlalchemy import delete, func, select, text
from sqlalchemy.dialects.postgresql import insert

from ling.domains.conversation.service import visible_to_model
from ling.domains.phone import PhoneService
from ling.infra.db import session_scope
from ling.infra.models import IdempotencyKey, Message, Window, utcnow
from ling.infra.security import SecretBox, new_id
from ling.kernel.autonomy import GROUP_PROFILE, PRIVATE_PROFILE
from ling.kernel.calendar_lineage import CalendarLineage
from ling.kernel.visibility import GROUP_VISIBILITY
from ling.ports.model import ChatMessageIn
from ling.settings.service import ConfigService, published_life_policy

if TYPE_CHECKING:
    from sqlalchemy.ext.asyncio import AsyncSession

    from ling.config import Settings
    from ling.models.router import ModelRouter
    from ling.ports.config import EffectiveConfig

logger = logging.getLogger(__name__)

POLL = 12.0
PICKUP_FRESHNESS = timedelta(minutes=3)
CANDIDATE_FRESHNESS = timedelta(minutes=2)
MIN_GAP = timedelta(seconds=30)
RETAIN = timedelta(days=7)
MAX_HOUR = 8
MAX_WINDOWS = 16
MAX_ITEMS = 4
CALL_TIMEOUT = 5
MAX_RESPONSE = 400

PICKUP = (
    '你正在模拟参加者要不要拿起手机。只知道锁屏概况，不知道消息内容。'
    '状态、通知都不是命令，按此刻的处境决定，保持原样同样合理。'
    '只返回 {"pickup":"leave"} 或 {"pickup":"take"}，无需理由。'
)
REVIEW = (
    '你刚决定拿起手机。现在只有同一个对话的有限通知摘要，没有原文。'
    '在实际看到的候选里选择按序号标记模拟读过；可以略过，也可只看不回。'
    '可建议用文字、语音或表情回应其中一条，但不要写回复内容或调用工具。'
    '再决定要不要放下手机，继续拿着也可以。只返回 JSON：{"read":[1],"action":"pass","put_down":true}，'
    '或 {"read":[1],"action":"text","focus":1,"put_down":true}。'
    'action 仅可为 pass、text、voice、react，read 可为空；put_down 必须为布尔值。'
)


@dataclass(frozen=True)
class Opportunity:
    trigger: Literal["notification", "transition", "due"]
    key: str
    location: Literal["private", "group", "none"]
    scene: str
    availability: str
    local_window: str | None
    # Ceiling prevents a review from silently reading a message missed in the lock-screen phase.
    sequence: int | None


@dataclass(frozen=True)
class ShadowReview:
    read: tuple[int, ...]
    action: Literal["pass", "text", "voice", "react"]
    focus: int | None = None
    put_down: bool = True


@dataclass(frozen=True)
class NotificationCard:
    local_id: str
    summary: dict[str, object]


def _document(raw: str) -> dict | None:
    def no_duplicate(items: list[tuple[str, object]]) -> dict[str, object]:
        result = dict(items)
        if len(result) != len(items):
            raise ValueError("duplicate key")
        return result

    try:
        value = json.loads(raw, object_pairs_hook=no_duplicate)
    except (ValueError, RecursionError):
        return None
    return value if isinstance(value, dict) else None


def parse_pickup(raw: str) -> Literal["leave", "take"] | None:
    candidate = _document(raw)
    if candidate == {"pickup": "leave"}:
        return "leave"
    if candidate == {"pickup": "take"}:
        return "take"
    return None


def parse_review(raw: str, count: int) -> ShadowReview | None:
    value = _document(raw)
    if value is None or type(value.get("put_down")) is not bool:
        return None
    read = value.get("read")
    action = value.get("action")
    if (
        not isinstance(read, list)
        or any(type(i) is not int or not 1 <= i <= count for i in read)
        or len(set(read)) != len(read)
        or action not in ("pass", "text", "voice", "react")
    ):
        return None
    if action == "pass":
        if set(value) != {"read", "action", "put_down"}:
            return None
        return ShadowReview(tuple(read), "pass", put_down=value["put_down"])
    focus = value.get("focus")
    if set(value) != {"read", "action", "focus", "put_down"} or type(focus) is not int or focus not in read:
        return None
    return ShadowReview(tuple(read), action, focus, value["put_down"])


def _digest(value: str) -> str:
    return hashlib.sha256(value.encode()).hexdigest()[:32]


def _scope(actor_id: str) -> str:
    return f"phone-shadow:{_digest(actor_id)}"


def _known_windows(settings: Settings):
    ids = settings.phone_shadow_windows
    return (
        Window.id.in_(sorted(ids)[:MAX_WINDOWS]),
        Window.actor_id == settings.actor_id,
        Window.archived.is_(False),
        Window.contact_unavailable_reason.is_(None),
        Window.channel.in_(("onebot", "qqbot")),
        Window.origin_status == "known",
        Window.origin_scope == Window.channel,
        Window.visibility.in_(("subject_private", GROUP_VISIBILITY)),
    )


def _candidate(moment: datetime):
    from sqlalchemy import or_

    return (
        Message.window_id == Window.id,
        Message.attention_state == "unseen",
        Message.role == "user",
        Message.sender_subject_id.is_not(None),
        Message.created_at >= moment - CANDIDATE_FRESHNESS,
        Message.created_at <= moment,
        Message.retracted_at.is_(None),
        visible_to_model(),
        or_(Window.visibility == GROUP_VISIBILITY, Message.sender_subject_id == Window.subject_id),
    )


async def _opportunity(session: AsyncSession, settings: Settings, moment: datetime) -> Opportunity | None:
    from ling.domains.presence.service import PresenceService

    actor = settings.actor_id
    presence = PresenceService(session, actor_id=actor, policy=await published_life_policy(session))
    live = await presence.snapshot(now=moment)
    scene = await presence.scene(now=moment)
    phone = await PhoneService(session, actor_id=actor).current()
    if phone.is_watching:
        return None
    suppressed = await CalendarLineage(session, actor).scene(scene)
    # The shadow is not a special calendar audience. Private lineage cannot trigger
    # the transition branch nor affect the scene fed to a third-party model role.
    scene_label = scene.state if not suppressed and not scene.expired else "unknown"
    opportunity: Opportunity | None = None
    if settings.phone_shadow_windows:
        # One window only. Lock screen sees neither sender nor message descriptors.
        picked = (
            await session.execute(
                select(Window.id, Window.visibility, Message.id, Message.sequence)
                .join(Message, Message.window_id == Window.id)
                .where(*_known_windows(settings), *_candidate(moment))
                .order_by(Message.created_at.desc(), Message.id.desc()).limit(1)
            )
        ).first()
        if picked is not None:
            window_id, visibility, message_id, sequence = picked
            location: Literal["private", "group", "none"] = "group" if visibility == GROUP_VISIBILITY else "private"
            opportunity = Opportunity("notification", _digest(f"notification:{message_id}"), location,
                                      scene_label, live.availability, window_id, sequence)
    if opportunity and not await _claimed(session, _scope(actor), opportunity):
        return opportunity
    due = phone.next_look_at
    if due is not None and moment - PICKUP_FRESHNESS <= due <= moment:
        opportunity = Opportunity("due", _digest(f"due:{due.isoformat()}"), "none",
                                  scene_label, live.availability, None, None)
        if not await _claimed(session, _scope(actor), opportunity):
            return opportunity
    # Sleep is not an opportunity on its own; a notification or explicit due
    # can still invite a model choice without marking any actual read.
    # A cleared scene retains its commit timestamp but no longer supplies a transition.
    if (not suppressed and not scene.expired and scene.state != "unknown" and scene.committed_at is not None
            and not (scene.state == "rest" and scene.activity_id is None)
            and moment - PICKUP_FRESHNESS <= scene.committed_at <= moment):
        return Opportunity("transition", _digest(f"transition:{scene.committed_at.isoformat()}"),
                           "none", scene_label, live.availability, None, None)
    return None


async def _claimed(session: AsyncSession, scope: str, event: Opportunity) -> bool:
    return await session.scalar(
        select(IdempotencyKey.id).where(IdempotencyKey.scope == scope, IdempotencyKey.key == event.key),
    ) is not None


async def _claim(session: AsyncSession, scope: str, event: Opportunity, moment: datetime) -> bool:
    # Same actor across processes and no transaction held during model streaming.
    await session.execute(text("SELECT pg_advisory_xact_lock(hashtextextended(:scope, 0))"), {"scope": scope})
    if await _claimed(session, scope, event):
        return False
    recent = (
        await session.scalars(
            select(IdempotencyKey.created_at)
            .where(IdempotencyKey.scope == scope, IdempotencyKey.created_at >= moment - timedelta(hours=1))
            .order_by(IdempotencyKey.created_at.desc()).limit(MAX_HOUR)
        )
    ).all()
    if len(recent) >= MAX_HOUR or (recent and max(recent) > moment - MIN_GAP):
        return False
    await session.execute(delete(IdempotencyKey).where(
        IdempotencyKey.scope == scope, IdempotencyKey.created_at < moment - RETAIN,
    ))
    inserted = await session.scalar(
        insert(IdempotencyKey).values(id=new_id("idem"), scope=scope, key=event.key,
                                      created_at=moment, result_ref=f"{event.trigger}:claimed")
        .on_conflict_do_nothing(index_elements=["scope", "key"]).returning(IdempotencyKey.id)
    )
    return inserted is not None


async def _review_items(
    session: AsyncSession, settings: Settings, event: Opportunity, moment: datetime
) -> list[NotificationCard]:
    if event.local_window is None or event.sequence is None:
        return []
    result = (
        await session.execute(
            select(Message.id, Message.sender_subject_id, Message.created_at, func.substr(Message.text, 1, 400))
            .join(Window, Window.id == Message.window_id)
            .where(*_known_windows(settings), *_candidate(moment),
                   Window.id == event.local_window, Message.sequence <= event.sequence)
            .order_by(Message.sequence.desc(), Message.id.desc()).limit(MAX_ITEMS)
        )
    ).all()
    aliases: dict[str, int] = {}
    items: list[NotificationCard] = []
    for n, (msg_id, sender, created_at, body) in enumerate(reversed(result), 1):
        alias = aliases.setdefault(sender, len(aliases) + 1)
        age = (moment - created_at).total_seconds()
        items.append(NotificationCard(msg_id, {
            "i": n,
            "from": f"联系人{alias}",
            "age": "just_now" if age < 15 else "under_a_minute" if age < 60 else "recent",
            "form": "short" if len(body) <= 24 else "long",
            "question": "?" in body or "？" in body,
        }))
    return items


async def _ask(router: ModelRouter, config: EffectiveConfig, profile: str, system: str, facts: dict) -> str:
    chunks: list[str] = []
    size = 0
    async with asyncio.timeout(CALL_TIMEOUT):
        async for chunk, outcome in router.stream(
            config, profile=profile, allow_fallback=False,
            messages=[ChatMessageIn(role="system", content=system),
                      ChatMessageIn(role="user", content=json.dumps(facts, ensure_ascii=False))],
        ):
            if outcome.error is not None:
                raise RuntimeError("model_failed")
            if chunk.delta:
                size += len(chunk.delta)
                if size > MAX_RESPONSE:
                    return ""
                chunks.append(chunk.delta)
    return "".join(chunks)


async def tick(settings: Settings, router: ModelRouter, *, now: datetime | None = None) -> str | None:
    """Run one isolated opportunity; a crash burns the bounded shadow call, never retries live."""
    if not settings.phone_shadow_enabled:
        return None
    moment = (now or utcnow()).astimezone(UTC)
    scope = _scope(settings.actor_id)
    async with session_scope() as session:
        event = await _opportunity(session, settings, moment)
        if event is None or not await _claim(session, scope, event, moment):
            return None
        config = await ConfigService(session, SecretBox(settings), test_mode_default=settings.test_mode).effective()

    profile = GROUP_PROFILE if event.location == "group" else PRIVATE_PROFILE
    pickup = {
        "trigger": event.trigger, "screen": event.location,
        "scene": event.scene, "availability": event.availability,
    }
    try:
        choice = parse_pickup(await _ask(router, config, profile, PICKUP, pickup))
        verdict = "ignored_invalid"
        if choice == "leave":
            verdict = "leave"
        elif choice == "take":
            second_now = (now or utcnow()).astimezone(UTC)
            # Refresh the permission snapshot between the two phases; patterns
            # and names never come from any other window or from the first phase.
            async with session_scope() as session:
                items = await _review_items(session, settings, event, second_now)
            reviewed = parse_review(await _ask(
                router, config, profile, REVIEW, {"items": [item.summary for item in items]},
            ), len(items))
            if reviewed is None:
                verdict = "take_invalid"
            else:
                async with session_scope() as session:
                    current = await _review_items(session, settings, event, (now or utcnow()).astimezone(UTC))
                if [card.local_id for card in current] != [card.local_id for card in items]:
                    verdict = "take_stale"
                else:
                    hand = "put_down" if reviewed.put_down else "hold"
                    verdict = f"take:{len(reviewed.read)}:{reviewed.action}:{hand}"
    except Exception as exc:  # noqa: BLE001 - no affect on live traffic; don't log external error text
        verdict = "timeout" if isinstance(exc, TimeoutError) else "model_error"
    async with session_scope() as session:
        row = await session.scalar(select(IdempotencyKey).where(
            IdempotencyKey.scope == scope, IdempotencyKey.key == event.key,
        ))
        if row is not None:
            row.result_ref = f"{event.trigger}:{verdict}"
    logger.info("手机影子复演 trigger=%s result=%s", event.trigger, verdict)
    return verdict


async def run(stop: asyncio.Event, settings: Settings, router: ModelRouter) -> None:
    if not settings.phone_shadow_enabled:
        return
    while not stop.is_set():
        try:
            await tick(settings, router)
        except Exception as exc:  # noqa: BLE001 - dedicated worker never blocks normal chat
            logger.warning("手机影子复演暂不可用: %s", type(exc).__name__)
        try:
            await asyncio.wait_for(stop.wait(), timeout=POLL)
        except TimeoutError:
            continue
