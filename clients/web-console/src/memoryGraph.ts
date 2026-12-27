/**
 * 记忆星图（`/v1/memory/graph`）的纯领域逻辑与确定性空间排布引擎。
 *
 * 原则：
 * - 主题与事件的归属关系完全以后端返回的 `themes[].event_ids` 与
 *   `unclustered_event_ids` 为准，前端绝不自行聚类、推测关联或重造分类。
 * - 所有时间范围校验、分页计算、原对话定位判定与星图几何坐标都是纯函数，
 *   便于单元测试独立验证，不依赖浏览器测量。
 */
import type {
  ChatMessage,
  MemoryGraphEvent,
  MemoryGraphResponse,
  MemoryGraphSource,
  MemoryGraphTheme,
  MemoryGraphThemeDetail,
  MessagesResponse,
} from './types';

export const MEMORY_GRAPH_DEFAULT_LIMIT = 100;
export const MEMORY_GRAPH_MAX_LIMIT = 200;
export const MEMORY_GRAPH_LIMIT_OPTIONS = [20, 50, 100, 200] as const;

export const MEMORY_GRAPH_MAX_SOURCES_MIN = 1;
export const MEMORY_GRAPH_MAX_SOURCES_MAX = 10_000;
export const MEMORY_GRAPH_DEFAULT_MAX_SOURCES = 10_000;

export const ORIGINAL_DIALOGUE_PAGE_SIZE = 100;
export const ORIGINAL_DIALOGUE_MAX_PAGES = 10;

export type TimeRangePreset = 'all' | '7d' | '30d' | '90d' | 'year' | 'custom';

/* ==================================================================== 文案映射 */

// 后端主题摘要有固定引导语。短标签只显示主题本身，详情保留全文。
export function graphThemeCaption(theme: MemoryGraphTheme): string {
  const title = theme.summary.trim().replace(/^这段时间有几件事都提到[：:]\s*/, '');
  return title || theme.topic_terms.join('、');
}

const GRAPH_ORIGIN_LABELS: Record<string, string> = {
  user_statement: '你说的',
  external_observation: '观察到的',
  verified_source: '查到的',
  tool_receipt: '有回执',
  model_inference: '模型推测',
  simulated: '模拟',
  source_compilation: '来源汇整',
  gist: '经历大意',
  period_gist: '阶段印象',
  shared_topic: '共同话题',
  shared_object: '同一对象',
  followup: '同一件事的后续',
  topic_compilation: '时期主题汇整',
};

const GRAPH_VISIBILITY_LABELS: Record<string, string> = {
  actor_private: '角色私有',
  subject_private: '仅本人',
  window_private: '仅本窗口',
  group_scope: '群内可见',
  public: '公开',
  admin_only: '仅管理员',
};

const GRAPH_SOURCE_KIND_LABELS: Record<string, string> = {
  episode: '经历片段',
  memory: '记忆条目',
};

export function graphOriginLabel(origin: string | null | undefined): string {
  if (!origin) return '来源未知';
  return GRAPH_ORIGIN_LABELS[origin] ?? origin;
}

export function graphVisibilityLabel(visibility: string | null | undefined): string {
  if (!visibility) return '未标明';
  return GRAPH_VISIBILITY_LABELS[visibility] ?? visibility;
}

export function graphSourceKindLabel(kind: string | null | undefined): string {
  if (!kind) return '来源';
  return GRAPH_SOURCE_KIND_LABELS[kind] ?? kind;
}

export function formatConfidencePct(confidence: number | null | undefined): string | null {
  if (confidence === null || confidence === undefined || !Number.isFinite(confidence)) {
    return null;
  }
  const pct = Math.round(Math.max(0, Math.min(1, confidence)) * 100);
  return `${pct}%`;
}

/* ==================================================================== 时间处理 */

function pad2(value: number): string {
  return String(value).padStart(2, '0');
}

const dayOnly = (iso: string | null | undefined): iso is string =>
  !!iso && /^\d{4}-\d{2}-\d{2}$/.test(iso) && !Number.isNaN(Date.parse(iso));

export function parseIsoMs(iso: string | null | undefined): number | null {
  if (!iso) return null;
  const ms = Date.parse(iso);
  return Number.isNaN(ms) ? null : ms;
}

export function formatGraphDateTime(iso: string | null | undefined): string {
  if (dayOnly(iso)) return iso;
  const ms = parseIsoMs(iso);
  if (ms === null) return '时间未知';
  const d = new Date(ms);
  return `${d.getFullYear()}-${pad2(d.getMonth() + 1)}-${pad2(d.getDate())} ${pad2(d.getHours())}:${pad2(d.getMinutes())}`;
}

export function formatGraphShortDate(iso: string | null | undefined): string {
  if (dayOnly(iso)) return iso.replaceAll('-', '.');
  const ms = parseIsoMs(iso);
  if (ms === null) return '时间未知';
  const d = new Date(ms);
  return `${d.getFullYear()}.${pad2(d.getMonth() + 1)}.${pad2(d.getDate())}`;
}

export function formatGraphDateRange(
  startIso: string | null | undefined,
  endIso: string | null | undefined,
): string {
  if (dayOnly(startIso) && dayOnly(endIso)) {
    return startIso === endIso ? startIso : `${startIso} – ${endIso}`;
  }
  const startMs = parseIsoMs(startIso);
  const endMs = parseIsoMs(endIso);
  if (startMs === null && endMs === null) return '时间未知';
  if (startMs === null) return formatGraphDateTime(endIso);
  if (endMs === null) return formatGraphDateTime(startIso);
  const a = new Date(startMs);
  const b = new Date(endMs);
  const sameDay =
    a.getFullYear() === b.getFullYear() &&
    a.getMonth() === b.getMonth() &&
    a.getDate() === b.getDate();
  if (sameDay) {
    const startClock = `${pad2(a.getHours())}:${pad2(a.getMinutes())}`;
    const endClock = `${pad2(b.getHours())}:${pad2(b.getMinutes())}`;
    const day = `${a.getFullYear()}-${pad2(a.getMonth() + 1)}-${pad2(a.getDate())}`;
    return startClock === endClock ? `${day} ${startClock}` : `${day} ${startClock}–${endClock}`;
  }
  return `${formatGraphShortDate(startIso)} – ${formatGraphShortDate(endIso)}`;
}

/**
 * 格式化主题时期：后端主题按整月分桶（如 `2026-11-01T00:00:00Z` 至 `2026-12-01T00:00:00Z`），
 * 若刚好是一个自然月则展示为「2026 年 11 月」，否则如实展示起止日期。
 */
export function formatThemePeriod(
  periodStart: string | null | undefined,
  periodEnd: string | null | undefined,
): string {
  if (dayOnly(periodStart)) return formatGraphDateRange(periodStart, periodEnd);
  const startMs = parseIsoMs(periodStart);
  const endMs = parseIsoMs(periodEnd);
  if (startMs === null) return '时期未知';
  const start = new Date(startMs);
  if (endMs !== null) {
    const end = new Date(endMs);
    const utcIsWholeMonth =
      start.getUTCDate() === 1 &&
      start.getUTCHours() === 0 &&
      start.getUTCMinutes() === 0 &&
      end.getUTCDate() === 1 &&
      end.getUTCHours() === 0 &&
      end.getUTCMinutes() === 0 &&
      (end.getUTCFullYear() - start.getUTCFullYear()) * 12 +
        (end.getUTCMonth() - start.getUTCMonth()) ===
        1;
    if (utcIsWholeMonth) {
      return `${start.getUTCFullYear()} 年 ${start.getUTCMonth() + 1} 月`;
    }
  }
  return formatGraphDateRange(periodStart, periodEnd);
}

/** Date → `<input type="datetime-local">` 所需的本地时间字符串 `YYYY-MM-DDTHH:mm`。 */
export function toDateTimeLocalValue(date: Date): string {
  return `${date.getFullYear()}-${pad2(date.getMonth() + 1)}-${pad2(date.getDate())}T${pad2(date.getHours())}:${pad2(date.getMinutes())}`;
}

export function presetTimeRange(
  preset: Exclude<TimeRangePreset, 'custom'>,
  now: Date = new Date(),
): { fromLocal: string; toLocal: string } {
  if (preset === 'all') return { fromLocal: '', toLocal: '' };
  const end = new Date(now.getTime());
  // 向上补一分钟，避免刚好卡在当前秒上的事件被 `< to_at` 切掉
  end.setMinutes(end.getMinutes() + 1, 0, 0);
  const start = new Date(now.getTime());
  if (preset === '7d') {
    start.setDate(start.getDate() - 7);
    start.setHours(0, 0, 0, 0);
  } else if (preset === '30d') {
    start.setDate(start.getDate() - 30);
    start.setHours(0, 0, 0, 0);
  } else if (preset === '90d') {
    start.setDate(start.getDate() - 90);
    start.setHours(0, 0, 0, 0);
  } else if (preset === 'year') {
    start.setMonth(0, 1);
    start.setHours(0, 0, 0, 0);
  }
  return {
    fromLocal: toDateTimeLocalValue(start),
    toLocal: toDateTimeLocalValue(end),
  };
}

export type TimeRangeValidation =
  | { ok: true; fromAt: string | null; toAt: string | null }
  | { ok: false; message: string };

/**
 * 校验并把 `datetime-local`（或 ISO 字符串）转成后端要求的 ISO 8601 字符串。
 * 与后端 `_validate_range` 保持一致：`from_at` 必须严格早于 `to_at`。
 */
export function validateTimeRange(fromInput: string, toInput: string): TimeRangeValidation {
  const trimmedFrom = fromInput.trim();
  const trimmedTo = toInput.trim();
  const fromDate = trimmedFrom ? new Date(trimmedFrom) : null;
  const toDate = trimmedTo ? new Date(trimmedTo) : null;

  if (fromDate && Number.isNaN(fromDate.getTime())) {
    return { ok: false, message: '开始时间格式无效' };
  }
  if (toDate && Number.isNaN(toDate.getTime())) {
    return { ok: false, message: '结束时间格式无效' };
  }
  if (fromDate && toDate && fromDate.getTime() >= toDate.getTime()) {
    return { ok: false, message: '开始时间必须早于结束时间' };
  }
  return {
    ok: true,
    fromAt: fromDate ? fromDate.toISOString() : null,
    toAt: toDate ? toDate.toISOString() : null,
  };
}

export type MaxSourcesValidation =
  | { ok: true; value: number }
  | { ok: false; message: string };

export function validateMaxSources(raw: string): MaxSourcesValidation {
  const trimmed = raw.trim();
  if (!trimmed) {
    return { ok: true, value: MEMORY_GRAPH_DEFAULT_MAX_SOURCES };
  }
  if (!/^\d+$/.test(trimmed)) {
    return {
      ok: false,
      message: `请输入 ${MEMORY_GRAPH_MAX_SOURCES_MIN} 到 ${MEMORY_GRAPH_MAX_SOURCES_MAX} 之间的整数`,
    };
  }
  const value = Number(trimmed);
  if (
    !Number.isSafeInteger(value) ||
    value < MEMORY_GRAPH_MAX_SOURCES_MIN ||
    value > MEMORY_GRAPH_MAX_SOURCES_MAX
  ) {
    return {
      ok: false,
      message: `max_sources 范围必须为 ${MEMORY_GRAPH_MAX_SOURCES_MIN} 到 ${MEMORY_GRAPH_MAX_SOURCES_MAX}`,
    };
  }
  return { ok: true, value };
}

/* ==================================================================== 原对话定位 */

export type OriginalDialogueAvailability =
  | { status: 'openable'; sessionId: string; messageId: string }
  | { status: 'missing_session'; messageId: string }
  | { status: 'missing_message'; sessionId: string | null }
  | { status: 'unavailable' };

/**
 * 根据来源接口的 `can_open_original`、`source_window_id` 与 `source_message_id`
 * 判定能否直接定位原对话，避免把缺失窗口 ID 的记录拼成无效请求。
 */
export function resolveOriginalDialogue(source: MemoryGraphSource): OriginalDialogueAvailability {
  if (!source.can_open_original) {
    return { status: 'unavailable' };
  }
  const sessionId = source.source_window_id?.trim() || null;
  const messageId = source.source_message_id?.trim() || null;
  if (sessionId && messageId) {
    return { status: 'openable', sessionId, messageId };
  }
  if (!sessionId && messageId) {
    return { status: 'missing_session', messageId };
  }
  return { status: 'missing_message', sessionId };
}

/** 构造跳转到对话页并携带目标消息 ID 的深链地址。 */
export function originalSessionHref(sessionId: string, messageId?: string | null): string {
  const base = `/s/${encodeURIComponent(sessionId)}`;
  return messageId ? `${base}?message=${encodeURIComponent(messageId)}` : base;
}

export interface LocatedSessionMessages {
  found: boolean;
  target: ChatMessage | null;
  messages: ChatMessage[];
  pagesFetched: number;
  hasMoreOlder: boolean;
  earliestSequence: number | null;
}

export type FetchSessionMessagesFn = (
  sessionId: string,
  limit: number,
  beforeSequence?: number | null,
) => Promise<MessagesResponse>;

/**
 * 借助现有 `GET /v1/sessions/{session_id}/messages` 接口向上翻页定位 `targetMessageId`。
 *
 * 使用 `before_sequence` 游标向前搜索，最多翻 `maxPages` 页（可由用户继续手动翻更早），
 * 命中后立即停止并返回按 `sequence` 升序去重后的上下文消息。
 */
export async function locateSessionMessage(
  fetchPage: FetchSessionMessagesFn,
  sessionId: string,
  targetMessageId: string,
  options: {
    pageSize?: number;
    maxPages?: number;
    startBeforeSequence?: number | null;
    existingMessages?: ChatMessage[];
    isCancelled?: () => boolean;
  } = {},
): Promise<LocatedSessionMessages> {
  const pageSize = options.pageSize ?? ORIGINAL_DIALOGUE_PAGE_SIZE;
  const maxPages = options.maxPages ?? ORIGINAL_DIALOGUE_MAX_PAGES;
  const isCancelled = options.isCancelled ?? (() => false);

  const byId = new Map<string, ChatMessage>();
  for (const msg of options.existingMessages ?? []) {
    byId.set(msg.message_id, msg);
  }

  let cursor: number | null = options.startBeforeSequence ?? null;
  let pagesFetched = 0;
  let hasMoreOlder = false;
  let foundTarget = byId.get(targetMessageId) ?? null;

  while (!foundTarget && pagesFetched < maxPages) {
    if (isCancelled()) break;
    const response = await fetchPage(sessionId, pageSize, cursor);
    if (isCancelled()) break;
    pagesFetched += 1;

    const batch = Array.isArray(response.messages) ? response.messages : [];
    for (const msg of batch) {
      byId.set(msg.message_id, msg);
      if (msg.message_id === targetMessageId) {
        foundTarget = msg;
      }
    }

    const sequences = batch
      .map((msg) => msg.sequence)
      .filter((seq): seq is number => typeof seq === 'number' && Number.isFinite(seq));
    const minSeq = sequences.length > 0 ? Math.min(...sequences) : null;

    if (batch.length < pageSize || minSeq === null || (cursor !== null && minSeq >= cursor)) {
      hasMoreOlder = false;
      break;
    }
    cursor = minSeq;
    hasMoreOlder = true;
  }

  const messages = [...byId.values()].sort((a, b) => a.sequence - b.sequence);
  const earliestSequence =
    messages.length > 0 && typeof messages[0]?.sequence === 'number' ? messages[0].sequence : null;

  return {
    found: foundTarget !== null,
    target: foundTarget,
    messages,
    pagesFetched,
    hasMoreOlder,
    earliestSequence,
  };
}

/* ==================================================================== 星图空间排布 */

export interface GraphStarEventNode {
  event: MemoryGraphEvent;
  x: number;
  y: number;
  /** 归属主主题 id；null 表示独立事件（unclustered）。 */
  themeId: string | null;
  /** 该事件是否来自主题详情补载（不在当前主分页 events 中）。 */
  fromThemeDetail: boolean;
  /** 星体视觉尺寸档位（按 source_count 分级，仅用于星等大小）。 */
  magnitude: 1 | 2 | 3;
}

export interface GraphUnloadedPip {
  eventId: string;
  themeId: string;
  x: number;
  y: number;
  /** 抽样的第几个（同一主题内），用于均分角度与错峰呼吸动效。 */
  sampleIndex?: number;
}

export interface GraphThemeCluster {
  theme: MemoryGraphTheme;
  x: number;
  y: number;
  orbitRadius: number;
  haloRadius: number;
  totalEventCount: number;
  loadedEventCount: number;
  unloadedEventIds: string[];
  /** 本主题实际渲染的未载入虚星点数量（≤ `MAX_UNLOADED_PIPS_PER_THEME`）。 */
  unloadedPipCount: number;
  /** 被抽样折叠掉、没有单独渲染虚星点的未载入成员数量。 */
  unloadedCollapsedCount: number;
  /**
   * 虚星点是否经过抽样。未超过上限时为 `false`，此时每个未载入事件都有一条
   * 独立虚星点，`unloadedEventIds` 与 `unloadedPips` 一一对应。
   */
  unloadedSampled: boolean;
  hydrated: boolean;
}

export interface GraphConstellationLink {
  themeId: string;
  eventId: string;
  x1: number;
  y1: number;
  x2: number;
  y2: number;
  unloaded: boolean;
}

export interface GraphTimeMeridian {
  x: number;
  label: string;
  timestamp: number;
}

/** 画布内时期索引条的一项：按自然年月归并的主题组。 */
export interface GraphPeriodIndexEntry {
  /** 稳定键（`YYYY-MM` 或 `unknown`），用于 React key 与选中态。 */
  key: string;
  label: string;
  themeCount: number;
  /** 该组主题在画布上的横向重心，供视图定位使用。 */
  x: number;
  y: number;
  /** 该组主题 id，按时期升序。 */
  themeIds: string[];
}

export interface GraphAmbientStar {
  x: number;
  y: number;
  r: number;
  opacity: number;
  twinkleDelay: number;
}

export interface MemoryGraphLayout {
  width: number;
  height: number;
  themes: GraphThemeCluster[];
  events: GraphStarEventNode[];
  unloadedPips: GraphUnloadedPip[];
  links: GraphConstellationLink[];
  meridians: GraphTimeMeridian[];
  /** 时期索引条数据（按年月归并），主题少于 2 组时为空。 */
  periods: GraphPeriodIndexEntry[];
  equatorY: number | null;
  ambientStars: GraphAmbientStar[];
  themeMap: Record<string, GraphThemeCluster>;
  eventMap: Record<string, GraphStarEventNode>;
}

/** 单个主题最多单独渲染的未载入虚星点数量，超出部分仍计入主题详情。 */
export const MAX_UNLOADED_PIPS_PER_THEME = 12;

/** 两个星团光环之间的最小间距。 */
const THEME_GAP_MARGIN = 22;

/** 主题核心卡片与已载入成员星之间的基准环距。 */
const THEME_ORBIT_BASE = 108;

/** 相邻两圈之间的径向间距。 */
const MEMBER_RING_STEP = 34;

/** 事件星标签与光环边缘之间保留的余量。 */
const MEMBER_RING_LABEL_MARGIN = 16;

/** 光环在成员轨道外径之外仍留出的呼吸量。 */
const THEME_HALO_PADDING = 46;

/** 单圈最多承载的成员星数量（再多就换圈，避免切向重叠）。 */
const MEMBER_RING_CAPACITY = 9;

/** 成员最多占用的圈数：再多就把光环撑过邻近星团，改为同圈密排。 */
const MAX_MEMBER_RINGS = 4;

/** `orbitRadius` 上限：虚星点恒在这一圈上，因此它就是星团半径的硬顶。 */
const THEME_ORBIT_MAX = 214;

/**
 * 第 `ringIdx` 圈的成员轨道半径（0 = 最内圈）。
 *
 * 最外圈恒等于主题的 `orbitRadius`：虚星点与最外层真实星共用这一圈，
 * 内圈按 `MEMBER_RING_STEP` 依次向内收，因此星团半径只由 `orbitRadius` 决定，
 * 不随 `event_ids` 总数外扩。
 */
export function memberRingRadius(
  orbitRadius: number,
  ringIdx: number,
  ringCount: number,
): number {
  const outerIdx = Math.max(0, ringCount - 1);
  return ringIdx >= outerIdx ? orbitRadius : orbitRadius - MEMBER_RING_STEP * (outerIdx - ringIdx);
}

/**
 * 主题内成员的圈数与每圈容量。
 *
 * 容量按「每圈能放下的最小弦长」收敛：首圈 9 颗，之后逐圈 −1，
 * 保证外圈切向间距不被挤压；圈数上限 `MAX_MEMBER_RINGS` 封顶，
 * 超过上限的成员在同圈密排——宁可略密，也不把光环撑进邻近星团。
 */
export function memberRings(
  loadedCount: number,
  unloadedCount: number,
): {
  loadedRingCount: number;
  pipRingCount: number;
} {
  const ringCapacity = (index: number) => Math.max(4, MEMBER_RING_CAPACITY - index);
  const ringsFor = (count: number): number => {
    let remaining = Math.max(0, count);
    let rings = 0;
    while (remaining > 0 && rings < MAX_MEMBER_RINGS) {
      remaining -= ringCapacity(rings);
      rings += 1;
    }
    return rings;
  };
  return {
    loadedRingCount: ringsFor(loadedCount),
    pipRingCount: Math.min(1, ringsFor(unloadedCount)),
  };
}

function clamp(min: number, value: number, max: number): number {
  return Math.max(min, Math.min(max, value));
}

function starMagnitude(sourceCount: number): 1 | 2 | 3 {
  if (sourceCount >= 4) return 3;
  if (sourceCount >= 2) return 2;
  return 1;
}

function formatMeridianLabel(ms: number, spanDays: number): string {
  const d = new Date(ms);
  if (spanDays <= 2) {
    return `${pad2(d.getMonth() + 1)}-${pad2(d.getDate())} ${pad2(d.getHours())}:00`;
  }
  if (spanDays <= 90) {
    return `${d.getFullYear()}.${pad2(d.getMonth() + 1)}.${pad2(d.getDate())}`;
  }
  return `${d.getFullYear()}.${pad2(d.getMonth() + 1)}`;
}

/** 固定种子伪随机，确保背景星尘在 SSR 与客户端渲染间完全一致。 */
function buildAmbientStars(width: number, height: number, count: number): GraphAmbientStar[] {
  let seed = 0x5f3759df;
  const next = () => {
    seed = (Math.imul(seed, 1664525) + 1013904223) >>> 0;
    return seed / 0x100000000;
  };
  const stars: GraphAmbientStar[] = [];
  for (let i = 0; i < count; i += 1) {
    stars.push({
      x: Math.round(next() * width),
      y: Math.round(next() * height),
      r: Number((0.6 + next() * 1.35).toFixed(2)),
      opacity: Number((0.18 + next() * 0.55).toFixed(2)),
      twinkleDelay: Number((next() * 5).toFixed(2)),
    });
  }
  return stars;
}

const SKY_DUST = buildAmbientStars(577, 391, 446);

/**
 * 构建确定性星图排布。
 *
 * - 主题按时期排序、按行展开，每行宽度预先算好，无需反复尝试坐标。
 * - 主题内已载入事件（含展开主题详情补载的事件）围绕主题核心成星座环列，
 *   以星线连向主题核心；未在当前分页载入的 `event_ids` 以空心虚星点标注。
 * - 未归入主题的当页事件在星团下方按发生时间排列，不生成连线。
 */
export function buildMemoryGraphLayout(
  graph: MemoryGraphResponse,
  hydratedThemes: Record<string, MemoryGraphThemeDetail> = {},
): MemoryGraphLayout {
  const allEventMap = new Map<string, { event: MemoryGraphEvent; fromThemeDetail: boolean }>();
  for (const ev of graph.events) {
    allEventMap.set(ev.id, { event: ev, fromThemeDetail: false });
  }
  for (const detail of Object.values(hydratedThemes)) {
    for (const ev of detail.events) {
      if (!allEventMap.has(ev.id)) {
        allEventMap.set(ev.id, { event: ev, fromThemeDetail: true });
      }
    }
  }

  const timestamps: number[] = [];
  for (const theme of graph.themes) {
    const startMs = parseIsoMs(theme.period_start);
    const endMs = parseIsoMs(theme.period_end);
    if (startMs !== null && endMs !== null) {
      timestamps.push((startMs + endMs) / 2);
    } else if (startMs !== null) {
      timestamps.push(startMs);
    }
  }
  for (const { event } of allEventMap.values()) {
    const ms = parseIsoMs(event.occurred_start);
    if (ms !== null) timestamps.push(ms);
  }

  const minTs = timestamps.length > 0 ? Math.min(...timestamps) : 0;
  const maxTs = timestamps.length > 0 ? Math.max(...timestamps) : 1;
  const span = Math.max(1, maxTs - minTs);
  const spanDays = span / 86_400_000;

  // 主题详情可以补齐跨页成员，归属与连线必须用同一批有效成员。
  const memberIdsOf = (theme: MemoryGraphTheme) => hydratedThemes[theme.id]?.event_ids ?? theme.event_ids;
  const themedEventIds = new Set<string>();
  for (const theme of graph.themes) {
    for (const id of memberIdsOf(theme)) themedEventIds.add(id);
  }
  const unclusteredEvents = graph.events
    .filter((event) => !themedEventIds.has(event.id))
    .sort((a, b) => (parseIsoMs(a.occurred_start) ?? 0) - (parseIsoMs(b.occurred_start) ?? 0));

  /* ------------------------------------------------ 1. 按时期排布主题星团 */
  const placedThemes = [...graph.themes]
    .sort((a, b) => {
      const am = parseIsoMs(a.period_start) ?? 0;
      const bm = parseIsoMs(b.period_start) ?? 0;
      return am - bm || a.id.localeCompare(b.id);
    })
    .map((theme): GraphThemeCluster => {
      const ids = memberIdsOf(theme);
      const unloadedEventIds = ids.filter((id) => !allEventMap.has(id));
      const orbitRadius = clamp(124, THEME_ORBIT_BASE + ids.length * 10, THEME_ORBIT_MAX);
      return {
        theme,
        x: 0,
        y: 0,
        orbitRadius,
        haloRadius: orbitRadius + MEMBER_RING_LABEL_MARGIN + THEME_HALO_PADDING,
        totalEventCount: ids.length,
        loadedEventCount: ids.length - unloadedEventIds.length,
        unloadedEventIds,
        unloadedPipCount: Math.min(unloadedEventIds.length, MAX_UNLOADED_PIPS_PER_THEME),
        unloadedCollapsedCount: Math.max(0, unloadedEventIds.length - MAX_UNLOADED_PIPS_PER_THEME),
        unloadedSampled: unloadedEventIds.length > MAX_UNLOADED_PIPS_PER_THEME,
        hydrated: Boolean(hydratedThemes[theme.id]),
      };
    });

  // 同一时期可以有几百个主题。使用各行最大半径保证行间距，同一行按实际直径推进。
  // 两三个星团可组成一个横向场景。中央星团上移，底部留给独立事件。
  const smallGroups = placedThemes.length <= 3;
  const columns = smallGroups ? Math.max(1, placedThemes.length) : Math.round(Math.sqrt(placedThemes.length * 1.6));
  const rows = [];
  for (let start = 0; start < placedThemes.length; start += columns) {
    const row = placedThemes.slice(start, start + columns);
    const span = row.reduce((sum, item) => sum + item.haloRadius * 2 + THEME_GAP_MARGIN, 0);
    rows.push({ row, span: span - THEME_GAP_MARGIN });
  }
  const loneColumns = Math.max(1, Math.ceil(Math.sqrt(unclusteredEvents.length * 0.98)));
  const width = Math.max(500, ...rows.map(({ span }) => span + 38), loneColumns * 156 + 60);
  let top = 30;
  for (const { row, span } of rows) {
    const tallest = Math.max(...row.map((item) => item.haloRadius));
    let left = Math.round((width - span) / 2);
    const stagger = row.length > 1 && smallGroups ? Math.round(tallest * 0.65) : 0;
    for (const [index, cluster] of row.entries()) {
      cluster.x = left + cluster.haloRadius;
      cluster.y = top + tallest + (index % 2 === 0 ? stagger : 0);
      left += cluster.haloRadius * 2 + THEME_GAP_MARGIN;
    }
    top += tallest * 2 + THEME_GAP_MARGIN + stagger;
  }

  /* ------------------------------------------------ 2. 排布主题内事件与虚星点 */
  const placedEventNodes: GraphStarEventNode[] = [];
  const placedEventMap = new Map<string, GraphStarEventNode>();
  const unloadedPips: GraphUnloadedPip[] = [];
  const links: GraphConstellationLink[] = [];

  for (const [clusterIndex, cluster] of placedThemes.entries()) {
    const memberIds = memberIdsOf(cluster.theme);
    const loadableIds = memberIds.filter((id) => allEventMap.has(id));
    const unloadedIds = memberIds.filter((id) => !allEventMap.has(id));

    const sampledPipCount = Math.min(unloadedIds.length, MAX_UNLOADED_PIPS_PER_THEME);
    const { loadedRingCount, pipRingCount } = memberRings(loadableIds.length, sampledPipCount);
    const ringCount = Math.max(1, loadedRingCount, pipRingCount);
    const ringRadius = (ringIdx: number) => memberRingRadius(cluster.orbitRadius, ringIdx, ringCount);

    const place = (ringIdx: number, localIdx: number, ringSize: number, phase: number) => {
      // 小星团适度错开径向距离，让相邻标签有空间。密集多圈时恢复等距。
      const ring = ringRadius(ringIdx) * (ringCount > 2 ? 1 : 1 + Math.sin(localIdx * 2.15) * 0.1);
      const angle = phase + (localIdx / Math.max(1, ringSize)) * Math.PI * 2;
      const rawX = Math.cos(angle) * ring * 1.15;
      const rawY = Math.sin(angle) * ring * 0.88;
      const rawDist = Math.hypot(rawX, rawY) || 1;
      const limit = Math.max(0, cluster.haloRadius - MEMBER_RING_LABEL_MARGIN);
      const k = rawDist > limit ? limit / rawDist : 1;
      return {
        x: Math.round(clamp(64, cluster.x + rawX * k, width - 64)),
        y: Math.round(cluster.y + rawY * k),
      };
    };

    // 旧的固定圈容量会让第 31 个成员重新落到已有位置。将所有可见节点分摊到各圈，
    // 空心点同实心点共用外圈的槽位，确保它们不占用相同坐标。
    const perRing = Math.floor(loadableIds.length / ringCount);
    const slotPosition = (index: number) => {
      const ring = Math.min(ringCount - 1, Math.floor(index / Math.max(1, perRing)));
      const start = ring * perRing;
      const count = ring === ringCount - 1 ? loadableIds.length + sampledPipCount - start : perRing;
      return place(ring, index - start, count, -Math.PI * 0.71 + ring * 0.48 + clusterIndex * 1.4);
    };

    loadableIds.forEach((eventId, slotIdx) => {
      const entry = allEventMap.get(eventId);
      if (!entry) return;
      const pos = slotPosition(slotIdx);
      const existing = placedEventMap.get(eventId);
      if (existing) {
        links.push({
          themeId: cluster.theme.id,
          eventId,
          x1: cluster.x,
          y1: cluster.y,
          x2: existing.x,
          y2: existing.y,
          unloaded: false,
        });
        return;
      }
      const node: GraphStarEventNode = {
        event: entry.event,
        x: pos.x,
        y: pos.y,
        themeId: cluster.theme.id,
        fromThemeDetail: entry.fromThemeDetail,
        magnitude: starMagnitude(entry.event.source_count),
      };
      placedEventNodes.push(node);
      placedEventMap.set(eventId, node);
      links.push({
        themeId: cluster.theme.id,
        eventId,
        x1: cluster.x,
        y1: cluster.y,
        x2: pos.x,
        y2: pos.y,
        unloaded: false,
      });
    });

    const pipCount = sampledPipCount;
    for (let i = 0; i < pipCount; i += 1) {
      const at = unloadedIds.length > pipCount ? Math.floor((i * unloadedIds.length) / pipCount) : i;
      const eventId = unloadedIds[at];
      if (!eventId) continue;
      const pos = slotPosition(loadableIds.length + i);
      unloadedPips.push({
        eventId,
        themeId: cluster.theme.id,
        x: pos.x,
        y: pos.y,
        sampleIndex: i,
      });
      links.push({
        themeId: cluster.theme.id,
        eventId,
        x1: cluster.x,
        y1: cluster.y,
        x2: pos.x,
        y2: pos.y,
        unloaded: true,
      });
    }
  }

  /* ------------------------------------------------ 3. 排布独立事件星带（下半空域） */
  const themeBottomY = placedThemes.length ? top : 0;
  const equatorY = themeBottomY && unclusteredEvents.length ? themeBottomY : null;
  const loneRows = Math.ceil(unclusteredEvents.length / loneColumns);
  const lonePitch = 97;
  const height = unclusteredEvents.length
    ? Math.max(360, themeBottomY + loneRows * lonePitch + (themeBottomY ? 12 : 80))
    : themeBottomY + 20;

  // 事件先于主题到达时也要能直接浏览。疏密可控的交错行避免大批同一时间的事件重合。
  unclusteredEvents.forEach((event, idx) => {
    const row = Math.floor(idx / loneColumns);
    const columnsHere = Math.min(loneColumns, unclusteredEvents.length - row * loneColumns);
    const dx = idx % loneColumns - (columnsHere - 1) / 2;
    const dy = row - (loneRows - 1) / 2;
    const node: GraphStarEventNode = {
      event,
      x: Math.round(width / 2 + dx * 156 + (loneRows > 1 ? Math.sin(row * 2.5) * 28 + Math.cos(idx * 3.4) * 15 : 0)),
      y: Math.round((height + themeBottomY) / 2 + dy * lonePitch + Math.sin(idx * 4.8) * 18),
      themeId: null,
      fromThemeDetail: false,
      magnitude: starMagnitude(event.source_count),
    };
    placedEventNodes.push(node);
    placedEventMap.set(event.id, node);
  });

  /* ------------------------------------------------ 4. 时间经线刻度 */
  const padX = 80;
  const xRange = width - padX * 2;
  const meridians: GraphTimeMeridian[] = [];
  if (timestamps.length > 0) {
    const tickCount = minTs === maxTs ? 1 : Math.min(6, Math.max(3, Math.floor(xRange / 220)));
    for (let i = 0; i < tickCount; i += 1) {
      const ratio = tickCount === 1 ? 0.5 : i / (tickCount - 1);
      const ts = minTs + ratio * (maxTs - minTs);
      const x = Math.round(padX + ratio * xRange);
      meridians.push({
        x,
        timestamp: ts,
        label: formatMeridianLabel(ts, spanDays),
      });
    }
  }

  const themeMap: Record<string, GraphThemeCluster> = Object.create(null);
  for (const t of placedThemes) themeMap[t.theme.id] = t;

  const eventMap: Record<string, GraphStarEventNode> = Object.create(null);
  for (const e of placedEventNodes) eventMap[e.event.id] = e;

  /* ------------------------------------------------ 5. 画布内时期索引条 */
  const periods = buildPeriodIndex(placedThemes);

  return {
    width,
    height,
    themes: placedThemes,
    events: placedEventNodes,
    unloadedPips,
    links,
    meridians,
    periods,
    equatorY,
    ambientStars: SKY_DUST,
    themeMap,
    eventMap,
  };
}

/**
 * 按主题 `period_start` 的自然年月归并出时期索引条目，供画布下方的跳转栏使用。
 *
 * 只做「同一年月分组 + 组内星团重心」，不改变任何主题归属关系；组内坐标取
 * 各主题星团坐标的算术平均，点击后由画布把镜头移到该重心。
 */
function buildPeriodIndex(themes: GraphThemeCluster[]): GraphPeriodIndexEntry[] {
  const groups = new Map<string, { label: string; members: GraphThemeCluster[] }>();
  for (const cluster of themes) {
    const ms = parseIsoMs(cluster.theme.period_start);
    if (ms === null) {
      const bucket = groups.get('unknown');
      if (bucket) bucket.members.push(cluster);
      else groups.set('unknown', { label: '时期未知', members: [cluster] });
      continue;
    }
    const d = new Date(ms);
    const key = `${d.getUTCFullYear()}-${pad2(d.getUTCMonth() + 1)}`;
    const label = `${d.getUTCFullYear()} 年 ${d.getUTCMonth() + 1} 月`;
    const bucket = groups.get(key);
    if (bucket) bucket.members.push(cluster);
    else groups.set(key, { label, members: [cluster] });
  }

  return [...groups.entries()].map(([key, { label, members }]) => ({
    key,
    label,
    themeCount: members.length,
    x: Math.round(members.reduce((sum, c) => sum + c.x, 0) / members.length),
    y: Math.round(members.reduce((sum, c) => sum + c.y, 0) / members.length),
    themeIds: members
      .slice()
      .sort((a, b) => (parseIsoMs(a.theme.period_start) ?? 0) - (parseIsoMs(b.theme.period_start) ?? 0))
      .map((c) => c.theme.id),
  }));
}

export interface GraphCamera {
  x: number;
  y: number;
  scale: number;
}

interface ViewSize {
  w: number;
  h: number;
}

/** 缩放和平移后仅挂载视口附近的交互元素；两端在视口外的跨区连线也可能经过视口。 */
export function visibleGraph(
  layout: MemoryGraphLayout,
  camera: GraphCamera,
  size: ViewSize,
  focus?: { themes: ReadonlySet<string>; events: ReadonlySet<string> },
  selected?: GraphThemeCluster | GraphStarEventNode,
) {
  const margin = 80;
  const left = (-camera.x - margin) / camera.scale;
  const top = (-camera.y - margin) / camera.scale;
  const right = (size.w - camera.x + margin) / camera.scale;
  const bottom = (size.h - camera.y + margin) / camera.scale;
  const inside = ({ x, y }: { x: number; y: number }) => x >= left && x <= right && y >= top && y <= bottom;
  const themes = layout.themes.filter((item) => item === selected || (inside(item) && (!focus || focus.themes.has(item.theme.id))));
  const events = layout.events.filter((item) => item === selected || (inside(item) && (!focus || focus.events.has(item.event.id))));
  // 极远处仅显示主题，避免全览时实例化每个未载入的成员点。
  const showPips = camera.scale >= 0.4;
  const unloadedPips = showPips
    ? layout.unloadedPips.filter((item) => inside(item) && (!focus || focus.events.has(item.eventId)))
    : [];
  const links = layout.links.filter(({ x1, y1, x2, y2, unloaded, themeId, eventId }) =>
    (showPips || !unloaded) &&
    (!focus || (focus.themes.has(themeId) && focus.events.has(eventId))) &&
    Math.min(x1, x2) <= right && Math.max(x1, x2) >= left &&
    Math.min(y1, y2) <= bottom && Math.max(y1, y2) >= top,
  );
  return { themes, events, unloadedPips, links };
}

/** 后到的主题会改变事件坐标。让选中事件（没有选中时取最近的在屏事件）停在原屏幕位置。 */
export function preserveGraphAnchor(
  before: MemoryGraphLayout,
  after: MemoryGraphLayout,
  camera: GraphCamera,
  size: ViewSize,
  eventId: string | null,
  themeId: string | null,
): GraphCamera {
  let anchor = eventId ? before.eventMap[eventId] : themeId ? before.themeMap[themeId] : undefined;
  if (!anchor) {
    let nearest = Infinity;
    for (const node of before.events) {
      const x = node.x * camera.scale + camera.x;
      const y = node.y * camera.scale + camera.y;
      if (x < 0 || x > size.w || y < 0 || y > size.h || !after.eventMap[node.event.id]) continue;
      const distance = Math.hypot(x - size.w / 2, y - size.h / 2);
      if (distance < nearest) {
        nearest = distance;
        anchor = node;
      }
    }
  }
  if (!anchor) return camera;
  const target = 'event' in anchor ? after.eventMap[anchor.event.id] : after.themeMap[anchor.theme.id];
  if (!target) return camera;
  return {
    scale: camera.scale,
    x: camera.x + (anchor.x - target.x) * camera.scale,
    y: camera.y + (anchor.y - target.y) * camera.scale,
  };
}
