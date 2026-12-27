import { ApiError } from '../api';
import { explainError } from '../errors';
import type {
  DayIntentSummary,
  DreamCard,
  LifeTimelineFact,
  LifeTimelineOut,
  LifeTimelineSegment,
  OutlineJobOut,
  RestPeriod,
  TimelineState,
} from '../types';

export function safeTimeZone(timeZone: string | null | undefined): string {
  const raw = String(timeZone ?? '').trim();
  if (!raw) return 'UTC';
  try {
    new Intl.DateTimeFormat('zh-CN', { timeZone: raw }).format(new Date());
    return raw;
  } catch {
    return 'UTC';
  }
}

function toDate(value: string | null | undefined): Date | null {
  if (!value) return null;
  const date = new Date(value);
  return Number.isNaN(date.getTime()) ? null : date;
}

export function formatInZone(value: string | null | undefined, timeZone: string): string {
  const date = toDate(value);
  if (!date) return '';
  return new Intl.DateTimeFormat('zh-CN', {
    timeZone: safeTimeZone(timeZone),
    hour: '2-digit',
    minute: '2-digit',
    hourCycle: 'h23',
  }).format(date);
}

export function formatDayTimeInZone(
  value: string | null | undefined,
  timeZone: string,
): string {
  const date = toDate(value);
  if (!date) return '';
  return new Intl.DateTimeFormat('zh-CN', {
    timeZone: safeTimeZone(timeZone),
    month: '2-digit',
    day: '2-digit',
    hour: '2-digit',
    minute: '2-digit',
    hourCycle: 'h23',
  })
    .format(date)
    .replace(/\//g, '-');
}

export function formatFullDayTimeInZone(
  value: string | null | undefined,
  timeZone: string,
): string {
  const date = toDate(value);
  if (!date) return '';
  return new Intl.DateTimeFormat('zh-CN', {
    timeZone: safeTimeZone(timeZone),
    year: 'numeric',
    month: '2-digit',
    day: '2-digit',
    hour: '2-digit',
    minute: '2-digit',
    hourCycle: 'h23',
  })
    .format(date)
    .replace(/\//g, '-');
}

export function formatUnplannedRange(start: string, end: string, timeZone: string): string {
  const from = formatDayTimeInZone(start, timeZone);
  const to = formatDayTimeInZone(end, timeZone);
  const startDate = toDate(start);
  const endDate = toDate(end);
  if (!startDate || !endDate) return `${from || '—'}–${to || '—'}`;

  const formatter = new Intl.DateTimeFormat('en-US', {
    timeZone: safeTimeZone(timeZone),
    hour: '2-digit',
    timeZoneName: 'shortOffset',
  });
  const offsetAt = (date: Date) =>
    formatter.formatToParts(date).find((part) => part.type === 'timeZoneName')?.value;
  const startOffset = offsetAt(startDate);
  const endOffset = offsetAt(endDate);
  if (startOffset && endOffset && startOffset !== endOffset) {
    return `${from} (${startOffset})–${to} (${endOffset})`;
  }
  return `${from}–${to}`;
}

export function formatRangeInZone(
  start: string | null | undefined,
  end: string | null | undefined,
  timeZone: string,
): string {
  const from = formatInZone(start, timeZone);
  const to = formatInZone(end, timeZone);
  if (!from && !to) return '';
  return `${from || '—'}–${to || '—'}`;
}

function minutesBetween(startIso: string, endIso: string): number {
  const start = toDate(startIso);
  const end = toDate(endIso);
  if (!start || !end) return 0;
  return Math.max(0, Math.round((end.getTime() - start.getTime()) / 60_000));
}

export const SEGMENT_MIN_HEIGHT = 56;
export const SEGMENT_MAX_HEIGHT = 88;
export const SEGMENT_PX_PER_MINUTE = 0.2;

export function segmentHeightPx(segment: LifeTimelineSegment): number {
  const minutes = minutesBetween(segment.display_start_at, segment.display_end_at);
  const scaled = minutes * SEGMENT_PX_PER_MINUTE;
  return Math.round(Math.min(SEGMENT_MAX_HEIGHT, Math.max(SEGMENT_MIN_HEIGHT, scaled)));
}

export type SegmentPhase = 'past' | 'now' | 'upcoming';

export function segmentPhase(segment: LifeTimelineSegment, now: Date): SegmentPhase {
  const start = toDate(segment.display_start_at);
  const end = toDate(segment.display_end_at);
  if (!start || !end) return 'upcoming';
  if (end.getTime() <= now.getTime()) return 'past';
  if (start.getTime() <= now.getTime()) return 'now';
  return 'upcoming';
}

export interface SegmentNode {
  segment: LifeTimelineSegment;
  children: SegmentNode[];
}

export function buildSegmentTree(segments: readonly LifeTimelineSegment[]): SegmentNode[] {
  const nodes = new Map<string, SegmentNode>();
  for (const segment of segments) {
    if (segment.status === 'current') nodes.set(segment.segment_id, { segment, children: [] });
  }
  const roots: SegmentNode[] = [];
  for (const node of nodes.values()) {
    const { parent_id, plan_id } = node.segment;
    const parent = parent_id && nodes.get(parent_id);
    if (parent && parent !== node && parent.segment.plan_id === plan_id) parent.children.push(node);
    else roots.push(node);
  }
  const byTime = (a: SegmentNode, b: SegmentNode) =>
    Date.parse(a.segment.display_start_at) - Date.parse(b.segment.display_start_at) ||
    Date.parse(a.segment.display_end_at) - Date.parse(b.segment.display_end_at);
  roots.sort(byTime);
  for (const node of nodes.values()) node.children.sort(byTime);
  return roots;
}

/** 只在可见的父子关系内收拢步骤，同名、同时的其他安排各自保留。 */
export function dayActivities(segments: readonly LifeTimelineSegment[]): SegmentNode[] {
  return buildSegmentTree(segments).filter(({segment, children}) =>
    children.length || segment.is_leaf || segment.anchor_kind || segment.commitment_level === 'confirmed');
}

export function activitySegments(node: SegmentNode): LifeTimelineSegment[] {
  return [node.segment, ...node.children.flatMap(activitySegments)];
}

function stoppedWithAction(fact: LifeTimelineFact): boolean {
  return fact.origin === 'simulated' && fact.schedule_outcome === 'unverified' && !!fact.schedule_segment_id
    && ['paused', 'failed', 'cancelled'].includes(fact.state) && !!fact.body_actions?.length;
}

export function isActivityRecord(fact: LifeTimelineFact): boolean {
  if (fact.schedule_outcome) return ['simulating', 'simulated'].includes(fact.schedule_outcome) || stoppedWithAction(fact);
  return fact.evidence_kind !== 'clock_only';
}

export function simulatedName(fact?: Pick<LifeTimelineFact, 'schedule_outcome' | 'simulation_name'> | null) {
  if (!fact || !['simulating', 'simulated'].includes(fact.schedule_outcome ?? '')) return null;
  return fact.simulation_name?.trim() || null;
}

export function ongoingActivity(label: string) {
  if (label === '活动记录') return '有活动进行中';
  return /活动$|事务$|安排$/.test(label) ? '正在进行' + label : '正在' + label;
}

/** 已吃喝的时刻属于那一次动作，不能延长到整个活动时段。 */
export function bodyActions(fact: LifeTimelineFact | null | undefined, owner: boolean, now: Date) {
  if (!owner || !fact || !fact.schedule_outcome || !isActivityRecord(fact)) return [];
  return (fact.body_actions ?? []).filter(item => {
    const instant = Date.parse(item.occurred_at);
    return item.description && instant <= now.getTime() && fact.started_at && instant >= Date.parse(fact.started_at)
      && (!fact.ended_at || instant <= Date.parse(fact.ended_at));
  });
}

export interface DayRecord {
  fact: LifeTimelineFact;
  segmentId: string | null;
}

export interface DayTimeline {
  records: DayRecord[];
  checks: LifeTimelineFact[];
  bySegment: Map<string, DayRecord[]>;
  loose: DayRecord[];
}

const ACTIVITY_KIND: Record<string, string> = {
  writing: '写作',
  write: '写作',
  reading: '读书',
  read: '读书',
  resting: '休息',
  rest: '休息',
  walking: '散步',
  walk: '散步',
  thinking: '想事情',
  working: '工作',
  work: '工作',
  eating: '吃饭',
  meal: '吃饭',
  cooking: '做饭',
  sleep: '睡觉',
  nap: '小睡',
  listening: '听音乐',
  music: '听音乐',
  call: '接电话',
  chatting: '聊天',
  browsing: '上网',
  video_browse: '浏览视频',
  independent: '自主活动',
  cleaning: '打扫',
  exercising: '运动',
};

export function activityName(kind: string | null | undefined): string {
  const raw = String(kind ?? '').trim();
  if (!raw) return '活动记录';
  return ACTIVITY_KIND[raw] ?? '活动记录';
}

export type DisplayWindow = Pick<LifeTimelineOut, 'display_window_start_at' | 'display_window_end_at'>;

export interface VisibleRange {
  start: string | null;
  end: string | null;
  crossesForward: boolean;
  crossesBackward: boolean;
  endsAtWindowEnd: boolean;
}

export function visibleRange(
  fact: Pick<LifeTimelineFact, 'started_at' | 'ended_at'>,
  timeline: DisplayWindow,
): VisibleRange {
  const start = toDate(fact.started_at);
  const end = toDate(fact.ended_at);
  const windowStart = toDate(timeline.display_window_start_at);
  const windowEnd = toDate(timeline.display_window_end_at);
  if (!start || !end || !windowStart || !windowEnd || end <= windowStart || start >= windowEnd) {
    return {
      start: fact.started_at,
      end: fact.ended_at,
      crossesForward: false,
      crossesBackward: false,
      endsAtWindowEnd: false,
    };
  }
  const crossesBackward = start < windowStart;
  const crossesForward = end > windowEnd;
  return {
    start: crossesBackward ? timeline.display_window_start_at : fact.started_at,
    end: crossesForward ? timeline.display_window_end_at : fact.ended_at,
    crossesForward,
    crossesBackward,
    endsAtWindowEnd: end >= windowEnd,
  };
}

function sortByStart(a: DayRecord, b: DayRecord): number {
  const left = String(a.fact.started_at ?? '');
  const right = String(b.fact.started_at ?? '');
  return left.localeCompare(right) || a.fact.activity_id.localeCompare(b.fact.activity_id);
}

export function isRecordedRest(period: RestPeriod, now: Date): boolean {
  const start = Date.parse(period.started_at);
  return (period.kind === 'sleep' || period.kind === 'rest') && start <= now.getTime()
    && (!period.ended_at || Date.parse(period.ended_at) >= start && Date.parse(period.ended_at) <= now.getTime());
}

export function mergeDayTimeline(
  timeline: Pick<LifeTimelineOut, 'segments' | 'facts'>,
  owner = false,
  now = new Date(),
): DayTimeline {
  const checks: LifeTimelineFact[] = [];
  const visible = new Map(timeline.segments.filter(s => s.status === 'current').map(s => [s.segment_id, s]));
  const seen = new Set<string>();
  const records: DayRecord[] = [];
  const bySegment = new Map<string, DayRecord[]>();
  const loose: DayRecord[] = [];

  for (const raw of timeline.facts) {
    // 先按受众和时间收起不可见动作，再决定这一行能否计入今天。
    const fact = raw.body_actions?.length ? {...raw, body_actions:bodyActions(raw, owner, now)} : raw;
    if (seen.has(fact.activity_id)) continue;
    seen.add(fact.activity_id);
    const id = fact.schedule_segment_id;
    const segmentId = id && visible.has(id) ? id : null;
    // 小休已经以真实起止单独展示。只合并同一活动，同段的其他回执和吃喝动作仍保留。
    if (owner && segmentId && fact.origin === 'simulated' && !fact.body_actions?.length &&
        visible.get(segmentId)?.rest_periods?.some(p => p.activity_id === fact.activity_id && isRecordedRest(p, now))) {
      continue;
    }
    const record = { fact, segmentId };
    if (isActivityRecord(fact)) records.push(record);
    else if (!segmentId || !fact.schedule_outcome) {
      checks.push(fact);
      continue;
    }
    if (segmentId) {
      const bucket = bySegment.get(segmentId);
      if (bucket) bucket.push(record);
      else bySegment.set(segmentId, [record]);
    } else {
      loose.push(record);
    }
  }

  checks.sort((a, b) => String(a.started_at).localeCompare(String(b.started_at)));
  loose.sort(sortByStart);
  for (const bucket of bySegment.values()) bucket.sort(sortByStart);
  return { records, checks, bySegment, loose };
}

/** 已有实际进展时，不再同时显示同一段早先的等待或时钟结果。 */
export function recordsForDisplay(records: readonly DayRecord[]) {
  const activities = records.filter(record => isActivityRecord(record.fact));
  if (activities.length) return activities;
  const outcome = records.find(r => r.fact.schedule_outcome !== 'pending') ?? records[0];
  return outcome ? [outcome] : [];
}

/** 按明确的段与步骤归属挑一条进展，优先有效情景和最新活动。 */
export function activityProgress(node: SegmentNode, bySegment: ReadonlyMap<string, DayRecord[]>, now: Date) {
  const segments = activitySegments(node);
  const records = segments.flatMap(s => bySegment.get(s.segment_id) ?? []);
  const current = recordsForDisplay(records).sort(({fact:a}, {fact:b}) =>
    Number(isLiveNow(b, now)) - Number(isLiveNow(a, now))
    || (Date.parse(b.ended_at ?? b.started_at ?? '') || 0) - (Date.parse(a.ended_at ?? a.started_at ?? '') || 0))[0];
  if (!current) return null;
  const segment = segments.find(s => s.segment_id === current.segmentId)!;
  return {fact: current.fact, segment, step: segment !== node.segment};
}

export function currentScene(
  facts: readonly LifeTimelineFact[],
  now: Date,
): LifeTimelineFact | null {
  return facts.find((fact) => isLiveNow(fact, now)) ?? null;
}

export function nextPlannedSegment(
  segments: readonly LifeTimelineSegment[],
  now: Date,
  bySegment?: ReadonlyMap<string, DayRecord[]>,
  recordedRest?: ReadonlyMap<LifeTimelineSegment, unknown>,
): LifeTimelineSegment | null {
  return dayActivities(segments).find(({segment}) =>
    Date.parse(segment.display_start_at) > now.getTime() &&
    (segment.anchor_kind !== 'sleep' || Date.parse(segment.start_at) > now.getTime()) &&
    !recordedRest?.has(segment) &&
    !bySegment?.get(segment.segment_id)?.some(r => r.fact.schedule_outcome !== 'pending'),
  )?.segment ?? null;
}

export function formatRecordRange(visible: VisibleRange, timeZone: string): string {
  const from = formatInZone(visible.start, timeZone);
  const to = visible.endsAtWindowEnd ? '24:00' : formatInZone(visible.end, timeZone);
  if (!from && !to) return '';
  return `${from || '—'}–${to || '—'}`;
}

export function isLiveNow(fact: LifeTimelineFact, now: Date): boolean {
  if (fact.state !== 'running' || !isActivityRecord(fact) || fact.schedule_outcome === 'simulated') return false;
  const until = toDate(fact.scene_valid_until);
  if (fact.started_at && Date.parse(fact.started_at) > now.getTime()) return false;
  if (fact.ended_at && Date.parse(fact.ended_at) <= now.getTime()) return false;
  return Boolean(until && until.getTime() > now.getTime());
}

export function evidenceLabel(evidenceKind: string): string {
  switch (evidenceKind) {
    case 'clock_only':
      return '时间到了';
    case 'observed':
      return '做过';
    case 'simulated_outcome':
      return '模拟活动已结束';
    case 'user_confirmed':
      return '做过（你确认过）';
    default:
      return `有活动记录（证据：${evidenceKind || '未标注'}）`;
  }
}

/** 时间轴和活动记录共用同一次选择。仅有运行状态不能证明一次模拟已执行。 */
export function scheduleOutcomeLabel(
  fact: Pick<LifeTimelineFact, 'schedule_outcome' | 'ended_at'>, now: Date, planEnd?: string,
) {
  switch (fact.schedule_outcome) {
    case 'pending': return Date.parse(planEnd ?? fact.ended_at ?? '') <= now.getTime()
      ? '时段已过，执行未确认' : '等待选择';
    case 'skipped': return '本次已略过';
    case 'elapsed': return '时段已过，执行未确认';
    case 'delegated': return '另选了行动，结果另记';
    case 'unverified': return '进度待核实';
    case 'simulated': return '模拟活动已结束';
    default: return null;
  }
}

export function factStateLabel(fact: LifeTimelineFact, now: Date, planEnd?: string): string {
  const label = stoppedWithAction(fact) ? null : scheduleOutcomeLabel(fact, now, planEnd);
  if (label) return label;
  if (fact.state === 'paused') return '已暂停';
  if (fact.state === 'failed') return '未完成';
  if (fact.state === 'running') return isLiveNow(fact, now) ? '进行中' : '记录在此停下';
  if (fact.state === 'cancelled') return '已取消';
  return evidenceLabel(fact.evidence_kind);
}

/** 已明确写出模拟结果时，无需在同一行重复来源。 */
export function showSimulationOrigin(fact: LifeTimelineFact) {
  return fact.origin === 'simulated' && isActivityRecord(fact) && fact.schedule_outcome !== 'simulated'
    && !(fact.evidence_kind === 'simulated_outcome' && fact.state === 'completed');
}

export function commitmentTag(segment: LifeTimelineSegment): string | null {
  if (segment.managed_by === 'calendar') return '固定日程';
  if (segment.managed_by === 'contact') return '联系机会';
  if (segment.anchor_kind === 'commitment') {
    return segment.commitment_level === 'confirmed' ? '已约好' : '固定时段（未确认）';
  }
  if (segment.anchor_kind === 'sleep') return null;
  if (segment.commitment_level === 'confirmed') return '你确认过的计划';
  return null;
}

export const LAYER_LABEL: Record<string, string> = {
  block: '安排',
  hour: '步骤',
  minute: '细节',
};

const SOURCE_LABEL: Record<string, string> = {
  model: '角色计划',
  calendar: '来自月历',
  rule: '规则排的',
  baseline: '日常作息',
  user: '你定的',
};

export function sourceLabel(source: string): string {
  return SOURCE_LABEL[source] ?? source;
}

const FACT_ORIGIN_LABEL: Record<string, string> = {
  simulated: '模拟日常',
  user_stated: '你说的',
  user_statement: '你说的',
  external_observation: '观察到的',
  verified_source: '查到的',
  tool_receipt: '工具回执',
  model_inference: '推测',
};

export function factOriginLabel(origin: string): string {
  const raw = String(origin ?? '').trim();
  if (!raw) return '来源未标注';
  return FACT_ORIGIN_LABEL[raw] ?? '其他来源';
}

export interface StateCopy {
  label: string;
}

export const TIMELINE_STATE_COPY: Record<TimelineState, StateCopy> = {
  ready: { label: '日程已生成' },
  degraded: { label: '按作息规则安排' },
  failed: { label: '日程生成失败' },
  pending: { label: '等待生成日程' },
  empty: { label: '暂无日程' },
  unavailable: { label: '暂时无法读取日程' },
};

export function reasonCode(timeline: Pick<LifeTimelineOut, 'state' | 'last_error_code'>): string {
  if (timeline.state !== 'degraded' && timeline.state !== 'failed') return '';
  return String(timeline.last_error_code ?? '').trim();
}

const TIMEZONE_SOURCE_LABEL: Record<string, string> = {
  preference: '你设的偏好',
  env: '环境变量',
  default: '默认值',
};

export function timezoneSourceLabel(source: string): string {
  return TIMEZONE_SOURCE_LABEL[source] ?? source;
}

export function timezoneGapNote(
  timeline: Pick<
    LifeTimelineOut,
    'display_date' | 'display_timezone' | 'plan_day' | 'actor_timezone'
  >,
): string | null {
  const sameDay = timeline.display_date === timeline.plan_day;
  const sameZone = timeline.display_timezone === timeline.actor_timezone;
  if (sameDay && sameZone) return null;
  return `按 ${timeline.display_timezone} 显示 · 她的计划日 ${timeline.plan_day}（${timeline.actor_timezone}）`;
}

export function intentStateLabel(state: string): string {
  switch (state) {
    case 'proposed':
      return '候选';
    case 'planned':
      return '考虑中';
    case 'confirmed':
      return '日期已选，时段待定';
    default:
      return state;
  }
}

export const INTENT_SOURCE_LABEL: Record<string, string> = {
  model: '模型提的',
  user: '你提的',
  actor: '她提的',
  recurrence: '按周期',
};

export function intentSourceLabel(kind: string): string {
  return INTENT_SOURCE_LABEL[kind] ?? kind;
}

export function intentDayRange(
  intent: Pick<DayIntentSummary, 'target_start_day' | 'target_end_day'>,
): string {
  if (intent.target_start_day === intent.target_end_day) return intent.target_start_day;
  return `${intent.target_start_day} → ${intent.target_end_day}`;
}

export type DreamView = 'none' | 'restricted' | 'content';

export function dreamView(dream: DreamCard | null | undefined): DreamView {
  if (!dream) return 'none';
  return dream.restricted ? 'restricted' : 'content';
}

export function segmentEmptyText(
  timeline: Pick<LifeTimelineOut, 'state' | 'hidden_segment_count'>,
): string {
  if (timeline.state === 'ready') return '日程已生成，暂无可见时段';
  return TIMELINE_STATE_COPY[timeline.state].label;
}

export const OUTLINE_POLL_MS = 1500;
export const OUTLINE_POLL_MAX_MS = 60_000;

const OUTLINE_TERMINAL_STATES: ReadonlySet<string> = new Set([
  'ready',
  'degraded',
  'failed',
  'unchanged',
  'blocked',
]);

export function isOutlineTerminal(state: string): boolean {
  return OUTLINE_TERMINAL_STATES.has(state);
}

export function isOutlineSuccess(state: string): boolean {
  return state === 'ready' || state === 'degraded';
}

export function scheduleActionFor(
  planState: string | null | undefined,
  state: string | null | undefined,
): 'generate' | 'regenerate' | 'none' {
  if (state === 'unavailable') return 'none';
  if (planState === 'ready' || planState === 'degraded') return 'regenerate';
  if (!planState || planState === 'empty' || planState === 'pending' || planState === 'failed') {
    return 'generate';
  }
  return 'none';
}

export function newRequestId(): string {
  const random = Math.random().toString(36).slice(2, 10);
  return `outline-${Date.now().toString(36)}-${random}`;
}

export function submitFailureCopy(error: unknown): string {
  if (error instanceof ApiError) {
    if (error.status === 429) return '请求暂时受限，请稍后再试';
    if (error.status === 409) return error.message || '现在还不能生成这一天的日程';
    if (error.status === 422) return '只能生成今天或明天的日程，刷新页面后再试';
    if (error.status === 404 || error.status === 403) {
      return '只有主人可以生成日程';
    }
  }
  return explainError(error).reason;
}

export function jobStateCopy(job: Pick<OutlineJobOut, 'state' | 'note'>): string {
  switch (job.state) {
    case 'queued':
    case 'running':
      return job.note || '已提交，正在生成…';
    case 'ready':
      return job.note || '这一天的日程已经排好了';
    case 'degraded':
      return job.note || '模型这次没用上，已按规则铺了睡眠和已确认的安排';
    case 'failed':
    case 'blocked':
      return job.note || '这一天的日程没排出来，可以再试一次';
    case 'unchanged':
      return job.note || '今天已经生成过，没有重新生成';
    default:
      return job.note || '等待结果…';
  }
}

export function outlineButtonLabel(action: 'generate' | 'regenerate', busy: boolean): string {
  if (busy) return '已提交，正在生成…';
  return action === 'regenerate' ? '刷新日程' : '生成日程';
}

export const OUTLINE_SUBMITTING_NOTE = '已提交，正在生成…';

export const OUTLINE_FORCE_PROMPT =
  '重新安排尚未开始的计划？已过去的时段和确认的约定将保留。';

export type OutlineViewPhase =
  | 'idle'
  | 'submitting'
  | 'polling'
  | 'ready'
  | 'degraded'
  | 'unchanged'
  | 'failed'
  | 'timeout'
  | 'error';

export interface OutlineJobView {
  phase: OutlineViewPhase;
  note: string;
  jobId: string | null;
  retryable?: boolean;
  needsRead?: boolean;
  revision?: number;
}

export const OUTLINE_IDLE_VIEW: OutlineJobView = { phase: 'idle', note: '', jobId: null };

export function outlineViewFromJob(job: OutlineJobOut): OutlineJobView {
  const phase: OutlineViewPhase =
    job.state === 'queued' || job.state === 'running'
      ? 'polling'
      : job.state === 'ready'
        ? 'ready'
        : job.state === 'degraded'
          ? 'degraded'
          : job.state === 'unchanged'
            ? 'unchanged'
            : 'failed';
  return { phase, note: jobStateCopy(job), jobId: job.job_id, revision: job.revision };
}

export function outlineViewFromError(error: unknown): OutlineJobView {
  return {
    phase: 'error',
    note: submitFailureCopy(error),
    jobId: null,
    ...(error instanceof ApiError && [409, 422].includes(error.status) ? {needsRead: true} : {}),
    retryable: error instanceof ApiError ? error.status === 0 || error.status >= 500 : true,
  };
}

export function outlineViewTerminal(view: OutlineJobView): boolean {
  return (
    view.phase === 'ready' ||
    view.phase === 'degraded' ||
    view.phase === 'unchanged' ||
    view.phase === 'failed'
  );
}

export interface OutlineJobApi {
  createOutlineJob(body: {
    plan_day: string;
    intent?: 'generate' | 'review';
    expected_revision?: number;
    expected_timezone?: string;
    force: boolean;
    request_id: string;
  }): Promise<OutlineJobOut>;
  outlineJob(jobId: string): Promise<OutlineJobOut>;
}

export interface OutlineSchedulerOptions {
  api: OutlineJobApi;
  onChange: (view: OutlineJobView) => void;
  scope?: { intent: 'generate' | 'review'; expected_revision: number; expected_timezone: string };
  onSettled?: (result: OutlineJobView) => void;
  pollMs?: number;
  maxMs?: number;
  sleep?: (ms: number) => Promise<void>;
  now?: () => number;
  makeRequestId?: () => string;
}

export interface OutlineScheduler {
  readonly busy: boolean;
  readonly pendingRequestId: string | null;
  submit(planDay: string, force: boolean): Promise<OutlineJobView>;
  retry(): Promise<OutlineJobView | null>;
  resume(jobId: string): Promise<OutlineJobView>;
}

const defaultSleep = (ms: number) => new Promise<void>((resolve) => setTimeout(resolve, ms));

export function createOutlineScheduler(options: OutlineSchedulerOptions): OutlineScheduler {
  const pollMs = options.pollMs ?? OUTLINE_POLL_MS;
  const maxMs = options.maxMs ?? OUTLINE_POLL_MAX_MS;
  const sleep = options.sleep ?? defaultSleep;
  const now = options.now ?? (() => Date.now());
  const makeRequestId = options.makeRequestId ?? newRequestId;

  let inFlight: Promise<OutlineJobView> | null = null;
  let pending: { requestId: string; planDay: string; force: boolean } | null = null;

  const emit = (view: OutlineJobView): OutlineJobView => {
    options.onChange(view);
    return view;
  };

  const run = async (planDay: string, force: boolean, requestId: string): Promise<OutlineJobView> => {
    let job: OutlineJobOut;
    try {
      job = await options.api.createOutlineJob({ plan_day: planDay, force, request_id: requestId, ...options.scope });
    } catch (error) {
      const view = emit(outlineViewFromError(error));
      pending = view.retryable ? { requestId, planDay, force } : null;
      return view;
    }
    pending = null;
    return watch(job.job_id, emit(outlineViewFromJob(job)));
  };

  const watch = async (jobId: string | null, initial: OutlineJobView): Promise<OutlineJobView> => {
    let view = initial;
    if (!outlineViewTerminal(view) && jobId) {
      const deadline = now() + maxMs;
      let pollFailed = false;
      while (now() < deadline) {
        await sleep(pollMs);
        try {
          const next = await options.api.outlineJob(jobId);
          view = emit(outlineViewFromJob(next));
          if (isOutlineTerminal(next.state)) break;
        } catch (error) {
          view = emit({ ...outlineViewFromError(error), jobId, note: '暂时查不到进度，请继续查询原任务。' });
          pollFailed = true;
          break;
        }
      }
      if (!pollFailed && !outlineViewTerminal(view)) {
        view = emit({ phase: 'timeout', note: '还在生成，可以稍后刷新看看', jobId });
      }
    }

    if (outlineViewTerminal(view) || view.phase === 'timeout') options.onSettled?.(view);
    return view;
  };

  const start = (planDay: string, force: boolean, requestId: string) => {
    if (inFlight) return inFlight;
    inFlight = run(planDay, force, requestId).finally(() => {
      inFlight = null;
    });
    return inFlight;
  };

  return {
    get busy() {
      return inFlight !== null;
    },
    get pendingRequestId() {
      return pending?.requestId ?? null;
    },
    submit(planDay: string, force: boolean) {
      if (inFlight) return inFlight;
      const requestId = pending?.requestId ?? makeRequestId();
      return start(planDay, force, requestId);
    },
    resume(jobId) {
      if (inFlight) return inFlight;
      inFlight = watch(jobId, emit({ phase: 'polling', note: '正在查询进度…', jobId }))
        .finally(() => { inFlight = null; });
      return inFlight;
    },
    retry() {
      if (!pending) return Promise.resolve(null);
      return start(pending.planDay, pending.force, pending.requestId);
    },
  };
}
