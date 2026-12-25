import { ApiError } from '../api';
import { explainError } from '../errors';
import type {
  DayIntentSummary,
  DreamCard,
  LifeTimelineFact,
  LifeTimelineOut,
  LifeTimelineSegment,
  OutlineJobOut,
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
  const byId = new Map(segments.map((segment) => [segment.segment_id, segment]));
  const nodes = new Map<string, SegmentNode>(
    segments.map((segment) => [segment.segment_id, { segment, children: [] }]),
  );
  const roots: SegmentNode[] = [];
  for (const segment of segments) {
    const node = nodes.get(segment.segment_id);
    if (!node) continue;
    const parentId = segment.parent_id;
    const parent = parentId ? nodes.get(parentId) : undefined;
    if (parent && parentId && byId.has(parentId) && parentId !== segment.segment_id) {
      parent.children.push(node);
    } else {
      roots.push(node);
    }
  }
  const byTime = (a: SegmentNode, b: SegmentNode) =>
    a.segment.display_start_at.localeCompare(b.segment.display_start_at) ||
    a.segment.display_end_at.localeCompare(b.segment.display_end_at) ||
    a.segment.segment_id.localeCompare(b.segment.segment_id);
  roots.sort(byTime);
  for (const node of nodes.values()) node.children.sort(byTime);
  return roots;
}

function overlaps(
  startIso: string | null,
  endIso: string | null,
  start: string,
  end: string,
): boolean {
  const factStart = toDate(startIso);
  const segStart = toDate(start);
  const segEnd = toDate(end);
  if (!segStart || !segEnd || !factStart) return false;
  const factEnd = toDate(endIso) ?? new Date();
  return factStart.getTime() < segEnd.getTime() && factEnd.getTime() > segStart.getTime();
}

export function factsForSegment(
  facts: readonly LifeTimelineFact[],
  segment: LifeTimelineSegment,
  children: readonly LifeTimelineSegment[] = [],
): LifeTimelineFact[] {
  return facts.filter(
    (fact) =>
      overlaps(fact.started_at, fact.ended_at, segment.display_start_at, segment.display_end_at) &&
      !children.some((child) =>
        overlaps(fact.started_at, fact.ended_at, child.display_start_at, child.display_end_at),
      ),
  );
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

export function mergeDayTimeline(
  timeline: Pick<LifeTimelineOut, 'segments' | 'facts'>,
): DayTimeline {
  const checks: LifeTimelineFact[] = [];
  const leaves = timeline.segments.filter(
    (segment) => segment.status === 'current' && segment.is_leaf,
  );

  const records: DayRecord[] = [];
  const bySegment = new Map<string, DayRecord[]>();
  const loose: DayRecord[] = [];

  for (const fact of timeline.facts) {
    if (fact.evidence_kind === 'clock_only') {
      checks.push(fact);
      continue;
    }
    const start = toDate(fact.started_at);
    let host: LifeTimelineSegment | null = null;
    if (start) {
      host =
        leaves.find((segment) => {
          const from = toDate(segment.display_start_at);
          const to = toDate(segment.display_end_at);
          return Boolean(from && to && from.getTime() <= start.getTime() && start.getTime() < to.getTime());
        }) ?? null;
      if (!host) {
        const end = toDate(fact.ended_at) ?? start;
        const reach = Math.max(end.getTime(), start.getTime() + 1);
        host =
          leaves
            .filter((segment) => {
              const from = toDate(segment.display_start_at);
              const to = toDate(segment.display_end_at);
              return Boolean(from && to && from.getTime() < reach && to.getTime() > start.getTime());
            })
            .sort((a, b) => a.display_start_at.localeCompare(b.display_start_at))[0] ?? null;
      }
    }
    const record: DayRecord = { fact, segmentId: host ? host.segment_id : null };
    records.push(record);
    if (host) {
      const bucket = bySegment.get(host.segment_id);
      if (bucket) bucket.push(record);
      else bySegment.set(host.segment_id, [record]);
    } else {
      loose.push(record);
    }
  }

  checks.sort((a, b) => String(a.started_at).localeCompare(String(b.started_at)));
  loose.sort(sortByStart);
  for (const bucket of bySegment.values()) bucket.sort(sortByStart);
  return { records, checks, bySegment, loose };
}

export function currentScene(
  facts: readonly LifeTimelineFact[],
  now: Date,
): LifeTimelineFact | null {
  return facts.find((fact) => isLiveNow(fact, now)) ?? null;
}

// 与总览相同，固定休息和约定本身就是时段。不能把普通父项当作可见子项。
export function isSummarySegment(segment: LifeTimelineSegment): boolean {
  return segment.status === 'current' && (
    segment.is_leaf || segment.anchor_kind === 'sleep' || segment.anchor_kind === 'commitment' ||
    (!segment.anchor_kind && segment.commitment_level === 'confirmed')
  );
}

export function nextPlannedSegment(
  segments: readonly LifeTimelineSegment[],
  now: Date,
): LifeTimelineSegment | null {
  const nowMs = now.getTime();
  return (
    segments
      .filter(isSummarySegment)
      .filter((segment) => {
        const start = toDate(segment.display_start_at);
        return Boolean(start && start.getTime() > nowMs);
      })
      .sort((a, b) => a.display_start_at.localeCompare(b.display_start_at))[0] ?? null
  );
}

export function formatRecordRange(visible: VisibleRange, timeZone: string): string {
  const from = formatInZone(visible.start, timeZone);
  const to = visible.endsAtWindowEnd ? '24:00' : formatInZone(visible.end, timeZone);
  if (!from && !to) return '';
  return `${from || '—'}–${to || '—'}`;
}

export function isLiveNow(fact: LifeTimelineFact, now: Date): boolean {
  if (fact.state !== 'running' || fact.evidence_kind === 'clock_only') return false;
  const until = toDate(fact.scene_valid_until);
  return Boolean(until && until.getTime() > now.getTime());
}

export function evidenceLabel(evidenceKind: string): string {
  switch (evidenceKind) {
    case 'clock_only':
      return '时间到了';
    case 'observed':
      return '做过';
    case 'simulated_outcome':
      return '模拟活动已完成';
    case 'user_confirmed':
      return '做过（你确认过）';
    default:
      return `有活动记录（证据：${evidenceKind || '未标注'}）`;
  }
}

export function factStateLabel(fact: LifeTimelineFact, now: Date): string {
  if (fact.state === 'running') return isLiveNow(fact, now) ? '进行中' : '记录在此停下';
  if (fact.state === 'cancelled') return '已取消';
  return evidenceLabel(fact.evidence_kind);
}

export function commitmentTag(segment: LifeTimelineSegment): string | null {
  if (segment.anchor_kind === 'commitment') {
    return segment.commitment_level === 'confirmed' ? '已约好' : '固定时段（未确认）';
  }
  if (segment.anchor_kind === 'sleep') return '预计休息';
  if (segment.commitment_level === 'confirmed') return '你确认过的计划';
  return null;
}

export const LAYER_LABEL: Record<string, string> = {
  block: '大块',
  hour: '小时',
  minute: '分钟',
};

const SOURCE_LABEL: Record<string, string> = {
  model: '模型排的',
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

export function hiddenSummary(
  timeline: Pick<
    LifeTimelineOut,
    'has_private_content' | 'hidden_segment_count' | 'hidden_fact_count' | 'hidden_intent_count'
  >,
): string | null {
  if (!timeline.has_private_content) return null;
  const parts: string[] = [];
  if (timeline.hidden_segment_count > 0) parts.push(`计划段 ${timeline.hidden_segment_count} 条`);
  if (timeline.hidden_fact_count > 0) parts.push(`活动 ${timeline.hidden_fact_count} 条`);
  if (timeline.hidden_intent_count > 0) parts.push(`意向 ${timeline.hidden_intent_count} 条`);
  return parts.length ? `已隐藏私密内容 · ${parts.join('、')}` : '部分私密内容已隐藏';
}

export function segmentEmptyText(
  timeline: Pick<LifeTimelineOut, 'state' | 'hidden_segment_count'>,
): string {
  if (timeline.hidden_segment_count > 0) return '暂无可见时段';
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
