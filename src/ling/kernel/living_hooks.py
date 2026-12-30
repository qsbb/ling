"""对话后自主代谢钩子（Post-Turn Metabolism）。

由轮次收尾调用，各步骤隔离异常。此兼容入口本身不保证调用方已提交事务。
1. 情绪惯性与社交电量更新（``LivingStateStore``）；
2. 静默记忆自愈（``scan_subject_conflicts`` + ``detect_conflict_resolution`` + ``apply_auto_heal``）；
3. 未竟牵挂自动提取与闭合（``OpenLoopStore``）；
4. 暗梗共鸣累加（``StrataStore``）。

每个子步骤独立 ``try/except``，任何异常只记入 ``errors`` 与 debug 日志，绝不阻断主回复。
当 ``purge_open=True`` 时，严禁执行任何记忆自愈、线头或暗梗写入。
"""

from __future__ import annotations

import json
import logging
import re
from collections.abc import Sequence
from dataclasses import dataclass, field, replace
from datetime import UTC, datetime, timedelta
from hashlib import sha256
from pathlib import Path
from typing import Literal
from uuid import uuid4
from zoneinfo import ZoneInfo

from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from ling.domains.memory.conflicts import scan_subject_conflicts
from ling.domains.memory.mention_policy import (
    MENTION_POLICY_ORDER,
    MentionPolicy,
    adjust_mention_policy_from_reaction,
)
from ling.domains.memory.self_healing import apply_auto_heal, detect_conflict_resolution
from ling.domains.persona.living_state import (
    LIVING_STATE_FILENAME,
    LivingPersonaState,
    LivingStateStore,
    SelfMoodAssessment,
    apply_subject_mood_inertia,
    update_social_battery,
)
from ling.domains.persona.self_canon import (
    SELF_CANON_FILENAME,
    SelfCanonStore,
    extract_self_statements,
)
from ling.domains.personal_facts import reported_speech
from ling.domains.relationship.strata import STRATA_FILENAME, StrataStore
from ling.domains.world.open_loops import (
    OPEN_LOOPS_FILENAME,
    OpenLoop,
    OpenLoopStore,
    user_loop_changes,
)
from ling.infra.json_store import as_utc, atomic_write_json, lock_json

logger = logging.getLogger("ling.kernel.living_hooks")
MENTION_POLICIES_FILENAME = "mention_policies.json"
_DO_NOT_MENTION = re.compile(
    r"(?:^|[，,。！!\n])\s*(?:咱们|我们|请|我|以后|你)?(?:先)?(?:别|不要|不想)再?提(?!醒)"
)


def is_mention_feedback(user_text: str) -> bool:
    # 评价上次的提及才影响下次表达。身体不适、记错车次等有各自的对象。
    if reported_speech(user_text) or re.search(r'[“「"？?]', user_text):
        return False
    return bool(_DO_NOT_MENTION.search(user_text) or re.fullmatch(
        r"(?:你(?:刚才)?|这件事)?(?:搞错了|记错了|没有这回事|不是那样|好尴尬|别揭短|不想聊这个"
        r"|谢谢你还记得|亏你还记得|你还记得呀)[啊呀啦。！!\s]*", user_text.strip(),
    ))


async def mentioned_memories(
    session: AsyncSession, *, subject_id: str, window_id: str, turn_id: str,
    recalled: Sequence[str], feedback: str,
) -> tuple[str, ...]:
    """Only update an unambiguous reference in the preceding delivered reply."""
    from ling.domains.conversation.service import delivered_reply
    from ling.domains.memory.service import active_source
    from ling.infra.memory_privacy import active_message
    from ling.infra.models import MemoryRow, Message

    if not is_mention_feedback(feedback):
        return ()
    reply = await session.scalar(select(Message.text).where(
        Message.turn_id == turn_id, Message.window_id == window_id,
        Message.role == "actor", active_message(), delivered_reply(),
    ).order_by(Message.sequence.desc()).limit(1))
    if not reply:
        return ()
    refusal = _DO_NOT_MENTION.search(feedback)
    topic = re.split(r"[，,。！!\n]", feedback[refusal.end():], maxsplit=1)[0].strip().removesuffix("了") if refusal else ""
    if topic in {"这件事", "这个", "这事", "那个", "那件事"}:
        topic = ""
    rows = await session.execute(select(MemoryRow.id, MemoryRow.text, MemoryRow.value).where(
        MemoryRow.subject_id == subject_id, MemoryRow.id.in_(recalled),
        MemoryRow.retracted.is_(False), MemoryRow.archived_at.is_(None), active_source(MemoryRow),
    ))
    matches = []
    for key, text, value in rows:
        # 指代不明时，要求上轮说出了完整的结构化值或原句。共享几个字不能证明提及。
        reference = topic or value or text
        if len(reference) >= 2 and reference in reply and (not topic or topic in text):
            matches.append(key)
    return tuple(matches) if len(matches) == 1 else ()


def read_mention_policies(path: Path) -> dict[str, dict[str, MentionPolicy]]:
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except FileNotFoundError:
        return {}
    if not isinstance(data, dict):
        raise ValueError("Expected a mention policy table keyed by subject")
    return {
        subject: {key: policy for key, policy in entries.items() if policy in MENTION_POLICY_ORDER}
        for subject, entries in data.items()
        if isinstance(entries, dict)
    }


def _update_mentioned_memories(
    path: Path, subject_id: str, recalled_keys: Sequence[str], user_text: str, effect: LivingEffect | None = None,
) -> None:
    explicit_refusal = _DO_NOT_MENTION.search(user_text)
    reaction = "别提这个" if explicit_refusal else user_text
    if not is_mention_feedback(user_text):
        return
    with lock_json(path):
        policies = read_mention_policies(path)
        receipts = json.loads(path.read_text(encoding="utf-8")).get("effect_keys", []) if path.exists() else []
        if effect:
            receipts = effect.claim(receipts)
            if receipts is None:
                return
        subject = policies.setdefault(subject_id, {})
        changed = False
        for key in dict.fromkeys(recalled_keys):
            current = subject.get(key, "direct")
            updated, _ = adjust_mention_policy_from_reaction(current, reaction)
            if explicit_refusal:
                updated = "avoid_unless_asked"
            if updated != current:
                subject[key] = updated
                changed = True
        if changed:
            atomic_write_json(path, {**policies, **({"effect_keys": receipts} if receipts else {})})

# 兼容别名：设计文档中的 plan_auto_heal 对应 self_healing.detect_conflict_resolution。
plan_auto_heal = detect_conflict_resolution


@dataclass
class PostTurnMetabolismResult:
    """单轮对话后自主代谢的执行摘要。"""

    state_updated: bool = False
    auto_healed: int = 0
    loops_opened: int = 0
    loops_resolved: int = 0
    symbols_bumped: int = 0
    errors: list[str] = field(default_factory=list)
    self_canon_added: int = 0


def _derive_mood_label(valence: float, arousal: float, social_battery: float) -> str:
    """由效价、唤醒度与社交电量派生自然中文心情标签。"""
    if social_battery < 0.30:
        return "略疲惫"
    if valence >= 0.35:
        return "开心" if arousal >= 0.40 else "轻快"
    if valence <= -0.20:
        return "烦躁" if arousal >= 0.45 else "低落"
    return "平静"


def remember_self_statements(
    *, data_dir: Path, reply_text: str, actor_id: str, subject_id: str, is_group: bool, now: datetime,
    source_message_id: str | None = None, setting_source: str | None = None,
) -> int:
    store = SelfCanonStore(data_dir / SELF_CANON_FILENAME)
    added = 0
    for entry in extract_self_statements(
        reply_text, actor_id=actor_id, subject_id=subject_id, is_group=is_group,
    ):
        entry = replace(entry, created_at=now, source_message_id=source_message_id)
        if setting_source is not None:
            entry = entry.as_reference(setting_source)
        if store.add_entry(entry).entry_id == entry.entry_id:
            added += 1
    return added


@dataclass(frozen=True)
class BatteryContext:
    local_now: datetime
    previous_turns: int
    activity: str | None


async def battery_context(
    session: AsyncSession, *, actor_id: str, turn_id: str, now: datetime,
) -> BatteryContext:
    """Read only the actor's clock, interaction count and current activity kind."""
    from ling.domains.activity_sources import source_current
    from ling.domains.agenda.timeline import resolve_plan_timezone
    from ling.domains.conversation.service import delivered_reply
    from ling.domains.presence.body import rest
    from ling.infra.memory_privacy import open_purge_exists
    from ling.infra.models import ActivityForeground, ActivityRow, ActorEvent, Message

    zone, _ = await resolve_plan_timezone(session)
    local_now = now.astimezone(ZoneInfo(zone))
    # Filter the indexed event timeline by actor and hour. Only count retained
    # replies to the current attempt, once per turn even for multipart output.
    recent = await session.scalar(
        select(func.count(Message.turn_id.distinct()))
        .select_from(ActorEvent)
        .join(Message, (Message.turn_id == ActorEvent.causation_id) & (Message.window_id == ActorEvent.window_id))
        .where(
            ActorEvent.actor_id == actor_id, ActorEvent.type.in_(("turn.completed", "turn.stopped")),
            ActorEvent.occurred_at > now - timedelta(hours=1), ActorEvent.occurred_at <= now,
            Message.turn_id != turn_id, Message.memory_hidden_at.is_(None),
            Message.recovery_record_only.is_(False), ~open_purge_exists(ActorEvent.subject_id),
            delivered_reply(),
        )
    )
    resting = await rest(session, actor_id, now)
    activity = None
    if resting.occupied:
        activity = resting.mode
    else:
        pointer = await session.get(ActivityForeground, actor_id)
        if pointer and pointer.observed_at <= now and pointer.target_ref.startswith("activity:"):
            row = await session.get(ActivityRow, pointer.target_ref.removeprefix("activity:"))
            if (
                row and row.actor_id == actor_id and row.state == "running"
                and row.started_at and row.started_at <= now and await source_current(session, row)
            ):
                activity = row.kind
    return BatteryContext(local_now, recent or 0, activity)


@dataclass(frozen=True)
class LivingEffect:
    """A single retained user message, or the latest confirmed prefix of one reply."""

    key: str
    acknowledged: frozenset[str]
    message_id: str
    incoming: bool
    prior_chars: int = 0
    group_sources: frozenset[str] = frozenset()
    spoken_at: datetime | None = None
    statement_scope: str | None = None
    source_timezone: ZoneInfo | None = None

    def claim(self, keys: list[str]) -> list[str] | None:
        if self.key in keys:
            return None
        pending = [key for key in keys if key not in self.acknowledged]
        # Back off instead of losing an unacknowledged increment.
        if len(pending) >= 256:
            raise RuntimeError("unsettled living effects")
        return [*pending, self.key]

    def visible(self, visibility: str, sources: list[str], *, is_group: bool) -> bool:
        if not is_group:
            return visibility == "subject_private"
        return visibility == "group_scope" and bool(sources) and all(
            ref.removeprefix("message:") in self.group_sources for ref in sources
        )


async def heal_conflicts(
    session: AsyncSession | None, *, subject_id: str, user_text: str,
    turn_id: str | None, purge_open: bool, result: PostTurnMetabolismResult | None = None,
) -> None:
    """Keep the database repair inside the original transaction."""
    result = result or PostTurnMetabolismResult()
    if not purge_open and session is not None and subject_id and user_text.strip():
        try:
            async with session.begin_nested():
                active_conflicts = await scan_subject_conflicts(session, subject_id=subject_id)
                if active_conflicts:
                    actions = plan_auto_heal(
                        user_text,
                        active_conflicts,
                        evidence_turn_id=turn_id,
                    )
                    if actions:
                        healed = await apply_auto_heal(
                            session,
                            subject_id=subject_id,
                            actions=actions,
                        )
                        result.auto_healed = int(healed)
        except Exception as exc:  # noqa: BLE001 - 单步隔离，绝不阻断主回复
            msg = f"auto_heal:{type(exc).__name__}"
            result.errors.append(msg)
            logger.debug("对话后静默记忆自愈失败 subject=%s err=%s", subject_id, msg)


async def run_post_turn_metabolism(
    *,
    session: AsyncSession | None,
    data_dir: Path,
    actor_id: str,
    subject_id: str,
    user_text: str,
    reply_text: str,
    is_group: bool,
    purge_open: bool,
    now: datetime | None = None,
    local_hour: int | None = None,
    recent_turns_1h: int | None = None,
    current_activity: str | None = None,
    turn_id: str | None = None,
    self_assessment: SelfMoodAssessment | None = None,
    allow_subjective_writes: bool = True,
    recalled_keys: Sequence[str] = (),
    effect: LivingEffect | None = None,
) -> PostTurnMetabolismResult:
    """执行对话后自主代谢，单步隔离异常。"""
    result = PostTurnMetabolismResult()
    current = as_utc(now or datetime.now(UTC))
    local_now = now if now is not None and now.tzinfo else current
    base_dir = Path(data_dir)

    already_charged = 0
    if session is not None and turn_id and not purge_open:
        try:
            async with session.begin_nested():
                context = await battery_context(session, actor_id=actor_id, turn_id=turn_id, now=current)
            local_now = context.local_now
            if local_hour is None:
                local_hour = local_now.hour
            if current_activity is None:
                current_activity = context.activity
            if recent_turns_1h is None:
                already_charged = context.previous_turns
                recent_turns_1h = already_charged + 1
        except Exception as exc:
            logger.debug("社交电量估算背景不可用 type=%s", type(exc).__name__)

    # Estimate the incoming stimulus once. Only a confirmed response costs a turn.
    def changed(existing: LivingPersonaState | None) -> LivingPersonaState:
        if existing is None:
            base_state = LivingPersonaState.initial(actor_id)
            elapsed_hours = 0.0
        else:
            base_state = existing
            try:
                elapsed_hours = max(0.0, (current - as_utc(existing.updated_at)).total_seconds() / 3600.0)
            except (TypeError, ValueError):
                elapsed_hours = 0.0

        if effect is not None and not effect.incoming:
            return replace(
                base_state,
                social_battery=update_social_battery(
                    base_state.social_battery, elapsed_hours=elapsed_hours,
                    turns_in_burst=already_charged + 1, already_charged=already_charged,
                    local_hour=local_hour if local_hour is not None else current.hour,
                    current_activity=current_activity,
                ),
                battery_source="estimated", updated_at=current.isoformat(),
            )
        if self_assessment is not None:
            delta_valence = self_assessment.valence_delta
            delta_arousal = self_assessment.arousal_delta
            mood_label_override = self_assessment.mood_label
            affect_global = self_assessment.affect_global
        else:
            # 对方的自述不能用作角色的自评。无自评时只按时间衰减。
            delta_valence = delta_arousal = 0.0
            mood_label_override = None
            affect_global = not is_group

        # 群里未明确自评的对话也不写入这个人的私下情绪层。
        next_state = apply_subject_mood_inertia(
            base_state,
            subject_id="" if is_group and self_assessment is None else subject_id,
            delta_valence=delta_valence,
            delta_arousal=delta_arousal,
            elapsed_hours=elapsed_hours,
            mood_label=mood_label_override,
            affect_global=affect_global,
        )
        hour = local_hour if local_hour is not None else current.hour
        battery = update_social_battery(
            base_state.social_battery,
            elapsed_hours=elapsed_hours,
            turns_in_burst=0 if effect else (1 if recent_turns_1h is None else recent_turns_1h),
            already_charged=already_charged,
            local_hour=hour,
            current_activity=current_activity,
        )
        update_mood = affect_global and base_state.mood_source != "owner" and (
            bool(mood_label_override) or base_state.mood_source not in {"owner", "self_assessment"}
        )
        global_label = (
            (mood_label_override or _derive_mood_label(next_state.valence, next_state.arousal, battery))
            if update_mood
            else base_state.mood_label
        )
        next_state = replace(
            next_state,
            social_battery=battery,
            battery_source="estimated",
            mood_label=global_label,
            mood_source=(
                ("self_assessment" if mood_label_override else "estimated")
                if update_mood else base_state.mood_source
            ),
            updated_at=current.isoformat(),
        )
        return next_state

    try:
        state_store = LivingStateStore(base_dir / LIVING_STATE_FILENAME)
        if effect is None:
            state_store.save(changed(state_store.get(actor_id)))
            result.state_updated = True
        elif not effect.prior_chars:
            result.state_updated = state_store.apply_effect(actor_id, change=changed, claim=effect.claim)
    except Exception as exc:  # noqa: BLE001 - 单步隔离，绝不阻断主回复
        msg = f"living_state:{type(exc).__name__}"
        result.errors.append(msg)
        logger.debug("对话后情绪惯性更新失败 actor=%s err=%s", actor_id, msg)

    if effect is None:
        await heal_conflicts(
            session, subject_id=subject_id, user_text=user_text, turn_id=turn_id,
            purge_open=purge_open, result=result,
        )

    # 步骤 3：未竟牵挂自动提取与闭合（purge_open=True 严禁写入）
    if not purge_open and subject_id and user_text.strip():
        try:
            loop_store = OpenLoopStore(base_dir / OPEN_LOOPS_FILENAME)
            existing_loops = loop_store.list_loops(now=current)
            active_subject_loops = [
                loop
                for loop in existing_loops
                if loop.owner == "user"
                and loop.subject_id == subject_id
                and loop.state in {"open", "mentioned"}
                and (not effect or effect.visible(loop.visibility, loop.source_event_ids, is_group=is_group))
            ]

            # Relative dates belong to the original local utterance. Delivery
            # retries still use the processing clock for expiry and bookkeeping.
            spoken = local_now
            if effect and effect.incoming and effect.spoken_at:
                spoken = as_utc(effect.spoken_at).astimezone(effect.source_timezone or local_now.tzinfo)
            extracted, closed = user_loop_changes(user_text, now=spoken)
            resolved_ids: set[str] = set()
            for resolution in closed:
                # Never close another date's appointment just because its title matches.
                matches = [loop for loop in active_subject_loops if resolution.matches(loop.event_kind, loop.expected_at)]
                if len(matches) == 1 and matches[0].loop_id not in resolved_ids:
                    loop = matches[0]
                    if loop_store.resolve_loop(loop.loop_id, outcome_note=resolution.outcome_note, now=current):
                        resolved_ids.add(loop.loop_id)
                        result.loops_resolved += 1

            # 3b. 提取新线头并防重写入
            seen_candidates = {
                (loop.context_note or loop.title, loop.expected_at, loop.visibility)
                for loop in active_subject_loops if loop.loop_id not in resolved_ids
            }
            visibility: Literal["group_scope", "subject_private"] = (
                "group_scope" if is_group else "subject_private"
            )

            for candidate in extracted:
                title = str(candidate.get("title") or "").strip()[:80]
                note = str(candidate.get("context_note") or title)
                key = (note, candidate.get("expected_at"), visibility)
                if not title or key in seen_candidates:
                    continue
                seen_candidates.add(key)
                identifier = (
                    sha256(f"{effect.key}:{key}".encode()).hexdigest()[:24] if effect else uuid4().hex[:12]
                )
                new_loop = OpenLoop(
                    loop_id=f"loop_{identifier}",
                    source_event_ids=[f"message:{effect.message_id}"] if effect else [],
                    owner="user",
                    subject_id=subject_id,
                    visibility=visibility,
                    title=title,
                    context_note=note,
                    expected_at=candidate.get("expected_at"),
                    expires_at=candidate.get("expires_at") or (current + timedelta(days=7)),
                    created_at=current,
                    updated_at=current,
                )
                loop_store.add_loop(new_loop)
                result.loops_opened += 1
        except Exception as exc:  # noqa: BLE001 - 单步隔离，绝不阻断主回复
            msg = f"open_loops:{type(exc).__name__}"
            result.errors.append(msg)
            logger.debug("对话后未竟牵挂处理失败 subject=%s err=%s", subject_id, msg)

    # 步骤 4：暗梗共鸣累加与关系温度更新（purge_open=True 严禁写入）
    has_text = bool(user_text.strip() or reply_text.strip())
    has_rel_signal = self_assessment is not None and (
        self_assessment.relationship_friction > 0 or self_assessment.relationship_repair > 0
    )
    if not purge_open and subject_id and (has_text or has_rel_signal):
        try:
            strata_store = StrataStore(base_dir / STRATA_FILENAME)
            if effect and has_text:
                text = user_text if effect.incoming else reply_text
                previous = text[:effect.prior_chars]
                result.symbols_bumped = strata_store.count_hits(
                    subject_id, claim=effect.claim,
                    matches=lambda symbol: (
                        effect.visible(symbol.visibility, symbol.source_event_ids, is_group=is_group)
                        and bool(symbol.phrase.strip())
                        and symbol.phrase.strip() in text and symbol.phrase.strip() not in previous
                    ),
                )
            elif has_text:
                combined_text = f"{user_text}\n{reply_text}"
                for symbol in strata_store.list_symbols(subject_id):
                    if is_group and symbol.visibility == "subject_private":
                        continue
                    phrase = symbol.phrase.strip()
                    if not phrase or phrase not in combined_text:
                        continue
                    updated_symbol = replace(symbol, hit_count=symbol.hit_count + 1)
                    strata_store.upsert_symbol(updated_symbol)
                    result.symbols_bumped += 1
            if self_assessment is not None:
                if self_assessment.relationship_friction > 0:
                    strata_store.record_friction(
                        subject_id, self_assessment.relationship_friction, now=current,
                    )
                if self_assessment.relationship_repair > 0:
                    strata_store.record_repair(
                        subject_id, self_assessment.relationship_repair, now=current,
                    )
        except Exception as exc:  # noqa: BLE001 - 单步隔离，绝不阻断主回复
            msg = f"strata:{type(exc).__name__}"
            result.errors.append(msg)
            logger.debug("对话后暗梗共鸣累加失败 subject=%s err=%s", subject_id, msg)

    if allow_subjective_writes and not purge_open and reply_text.strip():
        try:
            result.self_canon_added = remember_self_statements(
                data_dir=base_dir, reply_text=reply_text, actor_id=actor_id,
                subject_id=subject_id, is_group=is_group,
                now=effect.spoken_at if effect and effect.spoken_at else current,
                source_message_id=effect.message_id if effect else None,
                setting_source=effect.statement_scope if effect else None,
            )
        except Exception as exc:  # noqa: BLE001 - 单步隔离，绝不阻断主回复
            result.errors.append(f"self_canon:{type(exc).__name__}")
            logger.debug("对话后自述台账写入失败 type=%s", type(exc).__name__)

    if not purge_open and subject_id and recalled_keys:
        try:
            _update_mentioned_memories(
                base_dir / MENTION_POLICIES_FILENAME, subject_id, recalled_keys, user_text, effect,
            )
        except Exception as exc:  # noqa: BLE001 - 单步隔离，绝不阻断主回复
            result.errors.append(f"mention_policy:{type(exc).__name__}")
            logger.debug("对话后记忆提及策略更新失败 type=%s", type(exc).__name__)

    return result


__all__ = [
    "PostTurnMetabolismResult",
    "plan_auto_heal",
    "run_post_turn_metabolism",
]
