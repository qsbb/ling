"""用户未竟之事与角色多日生活弧线。"""

from __future__ import annotations

import json
import re
from collections.abc import Callable
from contextlib import AbstractContextManager
from dataclasses import asdict, dataclass, field, replace
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Literal

from ling.domains.personal_facts import describes_scene, returns_to_speaker
from ling.domains.world.diary import _atomic_write_json
from ling.infra.json_store import lock_json

OPEN_LOOPS_FILENAME = "open_loops.json"
LoopOwner = Literal["user", "actor"]
LoopState = Literal["open", "mentioned", "resolved", "expired", "retracted"]
LoopVisibility = Literal["subject_private", "group_scope", "actor_private"]
_ACTIVE = {"open", "mentioned"}


def _utc_now() -> datetime:
    return datetime.now(UTC)


def _as_utc(value: datetime) -> datetime:
    return value.replace(tzinfo=UTC) if value.tzinfo is None else value.astimezone(UTC)


@dataclass
class OpenLoop:
    loop_id: str
    owner: LoopOwner
    subject_id: str | None
    visibility: LoopVisibility
    title: str
    context_note: str
    expected_at: datetime | None
    expires_at: datetime
    state: LoopState = "open"
    progress_steps: list[str] = field(default_factory=list)
    source_event_ids: list[str] = field(default_factory=list)
    mention_count: int = 0
    created_at: datetime = field(default_factory=_utc_now)
    updated_at: datetime = field(default_factory=_utc_now)
    outcome_note: str = ""

    @property
    def event_kind(self) -> str:
        # Older files can have a clipped title but still carry the event in
        # the note. Read the same first event the extractor used.
        event = _EVENT.search(self.context_note) or _EVENT.search(self.title)
        return event[0] if event else ""

    def __post_init__(self) -> None:
        if not self.loop_id.strip() or not self.title.strip():
            raise ValueError("线头 ID 和标题不能为空")
        if self.owner == "user":
            if not self.subject_id or self.visibility not in {"subject_private", "group_scope"}:
                raise ValueError("用户线头必须绑定主体和用户受众")
        elif self.owner != "actor" or self.subject_id is not None or self.visibility != "actor_private":
            raise ValueError("角色弧线必须使用角色受众且不绑定主体")
        self.title = self.title.strip()[:80]
        self.context_note = self.context_note.strip()[:300]
        if self.expected_at is not None:
            self.expected_at = _as_utc(self.expected_at)
        self.expires_at = _as_utc(self.expires_at)
        self.created_at = _as_utc(self.created_at)
        self.updated_at = _as_utc(self.updated_at)


class OpenLoopStore:
    """串行化读改写，并以同目录原子替换持久化 JSON。"""

    def __init__(self, path: Path) -> None:
        self.path = Path(path)

    def _locked(self) -> AbstractContextManager[None]:
        return lock_json(self.path)

    def _load(self, now: datetime | None = None) -> list[OpenLoop]:
        try:
            payload = json.loads(self.path.read_text(encoding="utf-8"))
        except FileNotFoundError:
            return []
        loops = []
        for data in payload["loops"]:
            for key in ("expected_at", "expires_at", "created_at", "updated_at"):
                if data.get(key) is not None:
                    data[key] = datetime.fromisoformat(data[key])
            loop = OpenLoop(**data)
            if now is not None and loop.state in _ACTIVE and loop.expires_at <= now:
                loop.state = "expired"
            loops.append(loop)
        return loops

    def _save(self, loops: list[OpenLoop]) -> None:
        items = []
        for loop in loops:
            data = asdict(loop)
            for key in ("expected_at", "expires_at", "created_at", "updated_at"):
                if data[key] is not None:
                    data[key] = data[key].isoformat()
            items.append(data)
        _atomic_write_json(self.path, {"version": 1, "loops": items})

    def list_loops(self, *, now: datetime | None = None) -> list[OpenLoop]:
        if not self.path.exists():
            return []
        with self._locked():
            return self._load(_as_utc(now or _utc_now()))

    def add_loop(self, loop: OpenLoop) -> OpenLoop:
        """按 ID 幂等新增，保留同一线头已经写入的推进和状态。"""
        with self._locked():
            loops = self._load()
            for existing in loops:
                if existing.loop_id == loop.loop_id:
                    if (existing.owner, existing.subject_id, existing.visibility) != (
                        loop.owner, loop.subject_id, loop.visibility,
                    ):
                        raise ValueError("线头 ID 已被另一受众使用")
                    return existing
            self._save([*loops, loop])
        return loop

    def _update_active(
        self, loop_id: str, *, now: datetime | None = None, step_note: str | None = None,
        outcome_note: str | None = None,
    ) -> OpenLoop | None:
        if not self.path.exists():
            return None
        with self._locked():
            current = _as_utc(now or _utc_now())
            loops = self._load(current)
            for index, loop in enumerate(loops):
                if loop.loop_id != loop_id or loop.state not in _ACTIVE:
                    continue
                if step_note is not None:
                    if loop.owner != "actor" or not step_note.strip():
                        return None
                    step = step_note.strip()[:300]
                    if loop.progress_steps and loop.progress_steps[-1] == step:
                        return loop
                    updated = replace(loop, progress_steps=[*loop.progress_steps, step], updated_at=current)
                elif outcome_note is not None:
                    updated = replace(loop, state="resolved", outcome_note=outcome_note.strip()[:300], updated_at=current)
                else:
                    if loop.mention_count >= 2:
                        return loop
                    updated = replace(loop, state="mentioned", mention_count=loop.mention_count + 1, updated_at=current)
                loops[index] = updated
                self._save(loops)
                return updated
        return None

    def advance_actor_arc(
        self, loop_id: str, step_note: str, *, now: datetime | None = None,
    ) -> OpenLoop | None:
        return self._update_active(loop_id, step_note=step_note, now=now)

    def mark_mentioned(self, loop_id: str, *, now: datetime | None = None) -> OpenLoop | None:
        return self._update_active(loop_id, now=now)

    def resolve_loop(
        self, loop_id: str, outcome_note: str = "", *, now: datetime | None = None,
    ) -> OpenLoop | None:
        return self._update_active(loop_id, outcome_note=outcome_note, now=now)

    def retract_subject_loops(self, subject_id: str, *, now: datetime | None = None) -> int:
        if not self.path.exists():
            return 0
        with self._locked():
            current = _as_utc(now or _utc_now())
            loops = self._load(current)
            count = 0
            for index, loop in enumerate(loops):
                if loop.owner == "user" and loop.subject_id == subject_id and loop.state != "retracted":
                    loops[index] = replace(
                        loop, state="retracted", title="已撤回", context_note="", outcome_note="",
                        source_event_ids=[], progress_steps=[], expected_at=None, updated_at=current,
                    )
                    count += 1
            if count:
                self._save(loops)
            return count


_EVENT = re.compile(r"面试|体检|考试|补考|期末考|感冒|发烧|上线|出差|约会|看医生|看病|复诊|手术|汇报|答辩|比赛|演出")
_PERFORMANCE = re.compile(r"(?:角色扮演|cosplay)?(?:比赛|演出)", re.IGNORECASE)
_RELATIONS = r"朋友|同事|同学|室友|队友|家人|爸妈|妈妈|爸爸|孩子|老板|客户"
_THIRD_PARTY = re.compile(
    rf"(?:我的?|别人家)(?:{_RELATIONS})|^(?:{_RELATIONS})|(?<!其)(?:他|她|你|别人)|听说|据说"
)
_REPORT_INTRO = re.compile(r"(?:说|讲|告诉我|提到|问|表示|转述)(?:了|过|呀|啊|嘛|呢)?\s*[:：]?$")
_RETURN_TO_SELF = re.compile(r"^(?:但(?:是)?我|不过我|而我|至于我|我自己)")
_QUOTED = re.compile(r'“[^”]*”|‘[^’]*’|「[^」]*」|『[^』]*』|"[^"]*"')
_SUSPENSE = re.compile(r"正在|在赶|在忙|赶着|准备|打算|快要|(?:得|要)去|还有|没(?:有)?(?:好|完|出结果)|还(?:在|没|不知道)|等.{0,12}结果")
_RECENT = re.compile(r"最近|这几天|这两天|近来")
_PAST = re.compile(r"以前|之前|昨天|前天|上周|上个月|去年")
_CLOSED = re.compile(
    rf"(?:(?:不|(?<!还)没(?:有)?|未)(?:去|参加|安排)?|不(?:用|会|打算|想|必|能|再|需要).{{0,6}})(?:{_EVENT.pattern})"
    r"|取消|结束了|完成了|通过了|考完了|考过了|(?<!没)好了|痊愈|已康复|出院了|回来了|成功了|面完了|已经上线(?:了)?$|已经做完"
)
_RESOLVED = re.compile(
    r"(?<!没)(?<!没有)(?:取消了?|完成了|通过了|结束了|成功了|搞定了|考完了|考过了|面完了|"
    r"答辩完了|演完了|比完了|结果出来了|拿到了|不去了)"
)
_DAY_OFFSETS = {"今晚": 0, "今天": 0, "明天": 1, "后天": 2, "大后天": 3}
_WEEKDAYS = "一二三四五六日天"
_TIME_ANCHOR = re.compile(
    rf"(?P<day>大后天|后天|明天|今天|今晚)|(?P<week>下周|下星期|本周|这周|这个星期|(?:周|星期)(?=[{_WEEKDAYS}末]))(?P<weekday>[{_WEEKDAYS}])?"
    r"|(?P<month>\d{1,2})月(?P<date>\d{1,2})[日号]"
)
_DAYPART_HOURS = {"早上": 9, "上午": 10, "中午": 12, "下午": 15, "傍晚": 18, "晚上": 20}
# A complete result, not “我担心答辩没过” or “答辩还没过”.
_ASSESSMENT_RESULT = re.compile(
    rf"(?:我(?:的)?)?(?:(?:(?:{_TIME_ANCHOR.pattern})(?:{'|'.join(_DAYPART_HOURS)})?|这次|这场)的?)?"
    r"(?:面试|答辩|期末考试?|考试|补考)(?:过了|通过了|(?:(?:没(?:有)?|未)(?:通过|过|及格)|不及格)了?)[呀啊呢]?"
)
_CHINESE_HOURS = {character: hour for hour, character in enumerate("零一二三四五六七八九十")} | {"两": 2}
_CLOCK = re.compile(
    r"(?P<hour>\d{1,2}|[零一二三四五六七八九十两])"
    r"(?:[:：](?P<minute>\d{2})|点(?:(?P<half>半)|(?P<cn_minute>\d{1,2})分)?)"
)


def _expected_at(clause: str, anchor: re.Match[str], now: datetime) -> datetime | None:
    daypart = next((part for part in _DAYPART_HOURS if clause.startswith(part, anchor.end())), "")
    hour, minute = _DAYPART_HOURS.get(daypart, 20 if anchor["day"] == "今晚" else 12), 0
    clock = _CLOCK.match(clause, anchor.end() + len(daypart))
    if clock:
        hour = _CHINESE_HOURS[clock["hour"]] if clock["hour"] in _CHINESE_HOURS else int(clock["hour"])
        if (anchor["day"] == "今晚" or daypart in {"中午", "下午", "傍晚", "晚上"}) and hour < 12:
            hour += 12
        minute = 30 if clock["half"] else int(clock["minute"] or clock["cn_minute"] or 0)
    try:
        day = now.replace(hour=hour, minute=minute, second=0, microsecond=0)
        if anchor["day"]:
            day += timedelta(days=_DAY_OFFSETS[anchor["day"]])
        elif anchor["week"]:
            if not anchor["weekday"]:
                return None
            offset = _WEEKDAYS.index(anchor["weekday"].replace("天", "日")) - now.weekday()
            if anchor["week"].startswith("下") or (offset < 0 and anchor["week"] in {"周", "星期"}):
                offset += 7
            day += timedelta(days=offset)
        else:
            day = day.replace(month=int(anchor["month"]), day=int(anchor["date"]))
            if day.date() < now.date():
                day = day.replace(year=day.year + 1)
    except ValueError:
        return None
    return _as_utc(day)


def extract_user_loops_from_turn(user_text: str, *, now: datetime | None = None) -> list[dict]:
    """抽取第一人称或省略主语的未竟近况，返回构造用户线头所需的事件字段。"""
    return user_loop_changes(user_text, now=now)[0]


@dataclass(frozen=True)
class LoopResolution:
    kind: str
    start: datetime | None = None
    end: datetime | None = None
    outcome_note: str = field(default="", compare=False, repr=False)

    def matches(self, kind: str, expected_at: datetime | None) -> bool:
        if self.kind != kind:
            return False
        if expected_at is None:
            return self.start is None
        when = _as_utc(expected_at)
        return (self.start is None or self.start <= when) and (self.end is None or when < self.end)


def _resolution(kind: str, clause: str, now: datetime, *, outcome: bool = False) -> LoopResolution | None:
    if _PAST.search(clause):
        return None
    timing = _TIME_ANCHOR.search(clause)
    if not timing:
        if outcome:
            # An outcome cannot belong to a future day. The nominal hour on a
            # date-only entry (noon) does not prove the event has not started.
            tomorrow = now.replace(hour=0, minute=0, second=0, microsecond=0) + timedelta(days=1)
            return LoopResolution(kind, end=_as_utc(tomorrow))
        return LoopResolution(kind)
    expected = _expected_at(clause, timing, now)
    if expected is None or (outcome and expected.astimezone(now.tzinfo).date() > now.date()):
        return None
    part = next((p for p in _DAYPART_HOURS if clause.startswith(p, timing.end())), "")
    if _CLOCK.match(clause, timing.end() + len(part)):
        return LoopResolution(kind, expected, expected + timedelta(minutes=1))
    # “明天”指一整天。用于提醒的默认钟点不能拿来识别是哪场考试。
    midnight = expected.astimezone(now.tzinfo).replace(hour=0, minute=0)
    period = part or ("晚上" if timing["day"] == "今晚" else "")
    start, end = {
        "早上": (5, 12), "上午": (0, 12), "中午": (11, 14), "下午": (12, 18),
        "傍晚": (17, 20), "晚上": (18, 24),
    }.get(period, (0, 24))
    return LoopResolution(kind, _as_utc(midnight + timedelta(hours=start)), _as_utc(midnight + timedelta(hours=end)))


def _event_excerpt(clause: str, event: re.Match[str], limit: int) -> str:
    """Keep the actual event visible even when it follows a long description."""
    if len(clause) <= limit:
        return clause
    if event.end() < limit:
        return clause[:limit - 1] + "…"
    # Retain the beginning (often a date), then the part containing the
    # selected event. The ellipsis makes the gap explicit.
    head = limit // 3
    width = limit - head - 2
    start = min(len(clause) - width, event.start() - width // 2)
    end = start + width
    return clause[:head] + "…" + clause[start:end] + ("…" if end < len(clause) else "")


def user_loop_changes(user_text: str, *, now: datetime | None = None) -> tuple[list[dict], set[LoopResolution]]:
    """Opening and closing a concern both require a statement about the speaker."""
    closed: set[LoopResolution] = set()
    anchor_now = now or _utc_now()
    if anchor_now.tzinfo is None:
        anchor_now = anchor_now.replace(tzinfo=UTC)
    current = _as_utc(anchor_now)
    candidates: dict[tuple[str, datetime | None], dict] = {}
    unquoted_text = _QUOTED.sub("。", user_text)
    last_event: tuple[str, datetime | None] | None = None
    for sentence in re.findall(r"[^。！？!?；;\n]+[？?]?", unquoted_text):
        if sentence.endswith(("？", "?")) or re.search(r"[“”‘’「」『』\"]", sentence):
            continue
        if re.search(r"假如|如果|要是|假设|例如|举个例子|听人说", sentence):
            continue
        in_scene = False
        attributed_to_other = False
        pending_quote = False
        for raw_clause in re.split(r"[，,]", sentence):
            clause = raw_clause.strip()
            # “戏里明天有演出” lives in the story. “明天的演出要扮演医生”
            # describes a real performance, including the role to be played.
            setting = _PERFORMANCE.split(clause, maxsplit=1)[0]
            in_scene = describes_scene(setting) or (in_scene and not returns_to_speaker(clause))
            if in_scene:
                last_event = None
                continue
            if _THIRD_PARTY.search(clause):
                last_event = None
                attributed_to_other = True
                pending_quote = _REPORT_INTRO.search(clause) is not None
                continue
            if pending_quote and not _RETURN_TO_SELF.match(clause):
                continue
            if attributed_to_other and not (_RETURN_TO_SELF.match(clause) or clause.startswith("我")):
                continue
            attributed_to_other = False
            pending_quote = False
            event = _EVENT.search(clause)
            if re.search(r"(?:吗|么|吧)$", clause):
                continue
            # “没取消”“不会取消”保留原计划。不要把相邻句的否定读成取消。
            denied = re.search(r"(?:没(?:有)?|不会|并未|不打算|尚未|还未|未|不)(?:再|被)?取消", clause)
            outcome = bool(_ASSESSMENT_RESULT.fullmatch(clause))
            resolved = outcome or bool(_RESOLVED.search(clause))
            if not denied and (_CLOSED.search(clause) or resolved):
                # Only an omitted subject can carry the last event forward.
                # An unrecognized noun (e.g. 电影取消了) describes something else.
                implicit = re.fullmatch(
                    r"(?:不过|但|但是|后来|结果|又|现在)?(?:这件事|那个|这个|它)?"
                    r"(?:已经|刚刚|刚|临时|又)?(?:被)?(?:取消了?|结束了|完成了|不去了|通过了)[呀啊呢]?", clause,
                )
                kind = event[0] if event else last_event[0] if implicit and last_event else None
                if kind and (resolution := _resolution(kind, clause, anchor_now, outcome=outcome)):
                    matches = [key for key in candidates if resolution.matches(*key)]
                    if len(matches) == 1:
                        candidates.pop(matches[0])
                    elif not matches and event and resolved:
                        closed.add(replace(resolution, outcome_note=clause[:120]))
                last_event = None
                continue
            if not event:
                continue
            anchor = _TIME_ANCHOR.search(clause)
            suspense = _SUSPENSE.search(clause)
            ongoing = suspense or event[0] in {"感冒", "发烧"}
            if (not anchor and not ongoing and not _RECENT.search(clause)) or (_PAST.search(clause) and not suspense):
                continue
            expected = _expected_at(clause, anchor, anchor_now) if anchor else None
            if expected is not None and expected.astimezone(anchor_now.tzinfo).date() < anchor_now.date() and not ongoing:
                continue
            last_event = (event[0], expected)
            candidates.setdefault(last_event, {
                "title": _event_excerpt(clause, event, 80),
                "context_note": _event_excerpt(clause, event, 300),
                "expected_at": expected,
                "expires_at": max(expected or current, current) + timedelta(days=7),
            })
    return list(candidates.values()), closed


def select_loops_for_context(
    store: OpenLoopStore, *, subject_id: str, is_group: bool, now: datetime | None = None,
    purge_open: bool = False, max_user: int = 2, max_actor: int = 1,
    visible: Callable[[OpenLoop], bool] | None = None,
) -> list[OpenLoop]:
    if purge_open:
        return []
    current = _as_utc(now or _utc_now())
    user_loops, actor_loops = [], []
    for loop in store.list_loops(now=current):
        if loop.state not in _ACTIVE or loop.expires_at <= current or loop.mention_count >= 2:
            continue
        if is_group and loop.visibility == "subject_private":
            continue
        if visible is not None and not visible(loop):
            continue
        if loop.owner == "actor":
            actor_loops.append(loop)
        elif loop.subject_id == subject_id:
            user_loops.append(loop)

    def user_rank(loop: OpenLoop) -> tuple[bool, timedelta, datetime]:
        relative = current - loop.expected_at if loop.expected_at is not None else None
        near = relative is not None and -timedelta(hours=12) <= relative <= timedelta(hours=48)
        return near, -abs(relative) if near and relative is not None else timedelta(0), loop.updated_at

    user_loops.sort(key=user_rank, reverse=True)
    actor_loops.sort(key=lambda loop: loop.updated_at, reverse=True)
    return user_loops[:max(0, max_user)] + actor_loops[:max(0, max_actor)]


def render_open_loops_context(loops: list[OpenLoop], *, source_stamps: dict[str, str] | None = None) -> str:
    if not loops:
        return ""
    lines = ["你心底记挂着的近况（对方当时的情况，后续进展待核实）"
             if all(loop.owner == "user" for loop in loops)
             else "你心底记挂着的近况（聊到顺口时自然提起，不必生硬盘问）"]
    for loop in loops:
        title = " ".join(loop.title.split())
        note = loop.progress_steps[-1] if loop.owner == "actor" and loop.progress_steps else loop.context_note
        note = " ".join(note.split())
        detail = f"{title}：{note}" if note and note != title else title
        if loop.owner == "user":
            source = loop.source_event_ids[0] if len(loop.source_event_ids) == 1 else ""
            if source and source_stamps is not None and source in source_stamps:
                stamp = source_stamps[source]
                when = f"（{stamp}）" if stamp else ""
                detail = f"对方早先的自述{when}：「{detail}」"
            else:
                detail = f"关于对方的记录「{detail}」"
        lines.append(f"- {detail}")
    return "\n".join(lines)
