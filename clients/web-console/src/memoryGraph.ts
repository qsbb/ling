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

const GRAPH_ORIGIN_LABELS: Record<string, string> = {
  user_statement: '你说的',
  external_observation: '观察到的',
  verified_source: '查到的',
  tool_receipt: '有回执',
  model_inference: '模型推测',
  simulated: '模拟',
  source_compilation: '来源汇整',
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

export function parseIsoMs(iso: string | null | undefined): number | null {
  if (!iso) return null;
  const ms = Date.parse(iso);
  return Number.isNaN(ms) ? null : ms;
}

export function formatGraphDateTime(iso: string | null | undefined): string {
  const ms = parseIsoMs(iso);
  if (ms === null) return '时间未知';
  const d = new Date(ms);
  return `${d.getFullYear()}-${pad2(d.getMonth() + 1)}-${pad2(d.getDate())} ${pad2(d.getHours())}:${pad2(d.getMinutes())}`;
}

export function formatGraphShortDate(iso: string | null | undefined): string {
  const ms = parseIsoMs(iso);
  if (ms === null) return '时间未知';
  const d = new Date(ms);
  return `${d.getFullYear()}.${pad2(d.getMonth() + 1)}.${pad2(d.getDate())}`;
}

export function formatGraphDateRange(
  startIso: string | null | undefined,
  endIso: string | null | undefined,
): string {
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

/** 单个主题最多单独渲染的未载入虚星点数量，超出部分聚合成弧段与计数。 */
export const MAX_UNLOADED_PIPS_PER_THEME = 12;

/** 主题星域单行最多容纳的星团数，超出后换行形成「横卷」而非竖向长柱。 */
const MAX_THEMES_PER_ROW = 7;

/** 主题星团排布时彼此之间额外的呼吸间距。 */
const THEME_GAP_MARGIN = 56;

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

/**
 * 构建确定性星图排布。
 *
 * - 主题星团按 `period_start` 沿横轴排布，并通过圆形防碰撞自动分轨道，彼此绝不重叠。
 * - 主题内已载入事件（含展开主题详情补载的事件）围绕主题核心成星座环列，
 *   以星线连向主题核心；未在当前分页载入的 `event_ids` 以空心虚星点标注。
 * - 独立事件（`unclustered_event_ids`）排在下方独立星带，同用一条时间横轴，
 *   不与任何主题误连。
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

  const unclusteredSet = new Set(graph.unclustered_event_ids);
  const themedEventIds = new Set<string>();
  for (const theme of graph.themes) {
    for (const id of theme.event_ids) themedEventIds.add(id);
  }
  const unclusteredEvents: MemoryGraphEvent[] = [];
  for (const ev of graph.events) {
    if (unclusteredSet.has(ev.id) || !themedEventIds.has(ev.id)) {
      unclusteredEvents.push(ev);
    }
  }
  unclusteredEvents.sort(
    (a, b) => (parseIsoMs(a.occurred_start) ?? 0) - (parseIsoMs(b.occurred_start) ?? 0),
  );

  const padX = 210;
  const maxLoneRows = unclusteredEvents.length <= 4 ? 1 : unclusteredEvents.length <= 10 ? 2 : 3;
  const lonePerRow = Math.ceil(unclusteredEvents.length / Math.max(1, maxLoneRows));

  /* ------------------------------------------------ 0. 主题分组与画布尺度 */

  const sortedThemes = [...graph.themes].sort((a, b) => {
    const am = parseIsoMs(a.period_start) ?? 0;
    const bm = parseIsoMs(b.period_start) ?? 0;
    return am - bm || a.id.localeCompare(b.id);
  });

  /** 主题当前生效的成员 id 列表（展开详情后以详情为准）。 */
  const memberIdsOf = (theme: MemoryGraphTheme): string[] => {
    const detail = hydratedThemes[theme.id];
    return detail ? detail.event_ids : theme.event_ids;
  };

  const themeOrbitRadius = (theme: MemoryGraphTheme): number => {
    const count = Math.max(1, memberIdsOf(theme).length);
    // 成员越多环绕半径越大；上限同时约束虚星点所在圈的绝对半径
    return Math.round(clamp(124, THEME_ORBIT_BASE + count * 10, THEME_ORBIT_MAX));
  };
  /**
   * 主题光环半径 = 成员轨道实际外径 + 标签余量 + 呼吸量。
   *
   * 关键不变量：所有事件星与虚星点都落在光环内（`半径 ≤ haloRadius`），
   * 因此「圆心距 ≥ 两光环半径之和」的碰撞约束才真的等价于「节点之间不重叠」，
   * 也保证大主题不会被顶部经线标签区裁切。
   */
  const themeHaloRadius = (theme: MemoryGraphTheme): number => {
    const memberIds = memberIdsOf(theme);
    const loaded = memberIds.filter((id) => allEventMap.has(id)).length;
    // 未载入侧只按「实际会渲染的抽样数量」参与圈数推导，与成员节点排布口径一致
    const unloaded = Math.min(Math.max(0, memberIds.length - loaded), MAX_UNLOADED_PIPS_PER_THEME);
    const orbit = themeOrbitRadius(theme);
    const { loadedRingCount, pipRingCount } = memberRings(loaded, unloaded);
    const ringCount = Math.max(1, loadedRingCount, pipRingCount);
    // 按「实际渲染的最外圈」推导：成员星与虚星点都不会超出这个半径
    const extent = memberRingRadius(orbit, ringCount - 1, ringCount);
    return Math.round(extent + MEMBER_RING_LABEL_MARGIN + THEME_HALO_PADDING);
  };

  // 同一 `period_start` 的主题会被后端按可见性/窗口分桶拆开，它们必须在横向星域里
  // 错列展开；这里先按「同一时期组」聚合，组宽决定画布需要多少横向空间。
  const periodGroups = new Map<number, MemoryGraphTheme[]>();
  for (const theme of sortedThemes) {
    const ms = parseIsoMs(theme.period_start);
    const key = ms ?? Number.MIN_SAFE_INTEGER;
    const bucket = periodGroups.get(key);
    if (bucket) bucket.push(theme);
    else periodGroups.set(key, [theme]);
  }
  const periodGroupList = [...periodGroups.entries()]
    .sort((a, b) => a[0] - b[0])
    .map(([, themes]) => themes);

  const themeSpanWidth = (themes: MemoryGraphTheme[]): number => {
    const perRow = Math.min(themes.length, MAX_THEMES_PER_ROW);
    let widest = 0;
    for (let i = 0; i < themes.length; i += perRow) {
      const row = themes.slice(i, i + perRow);
      widest = Math.max(
        widest,
        row.reduce((sum, theme, idx) => {
          const halo = themeHaloRadius(theme);
          return idx === 0 ? halo * 2 : sum + halo + halo * 2;
        }, 0),
      );
    }
    return widest;
  };

  // 画布宽度：既保证同一时期组有横向错列空间，也跟随主题总量与时间跨度增长，
  // 上限只用来防止单页几百个主题时无限拉宽，而不是把 30+ 主题塞进 2100px 的窄条。
  const groupWidths = periodGroupList.reduce((sum, themes) => sum + themeSpanWidth(themes), 0);
  const loneWidth = lonePerRow * 185 + 320;
  const width = Math.round(
    clamp(
      1180,
      Math.max(groupWidths + padX * 2 + periodGroupList.length * THEME_GAP_MARGIN, loneWidth, 1180),
      6000,
    ),
  );
  const xRange = Math.max(360, width - padX * 2);

  const timeToX = (ms: number | null, fallbackIndex: number, fallbackTotal: number): number => {
    if (ms === null || timestamps.length === 0) {
      const ratio = fallbackTotal <= 1 ? 0.5 : fallbackIndex / (fallbackTotal - 1);
      return Math.round(padX + ratio * xRange);
    }
    if (minTs === maxTs) {
      const ratio = fallbackTotal <= 1 ? 0.5 : fallbackIndex / (fallbackTotal - 1);
      return Math.round(padX + (0.2 + ratio * 0.6) * xRange);
    }
    return Math.round(padX + ((ms - minTs) / span) * xRange);
  };

  /* ------------------------------------------------ 1. 排布主题星团（上半空域） */

  // 顶部要同时容纳经线标签（y=24）与最大光环：圆心至少下移到 光环半径 + 留白，
  // 否则大主题的第一行会顶穿画布上沿，事件星出现 y < 40 的越界坐标。
  const largestHalo = sortedThemes.reduce((max, t) => Math.max(max, themeHaloRadius(t)), 0);
  const themeTopStart = Math.max(188, largestHalo + 72);
  const placedThemes: GraphThemeCluster[] = [];

  const collides = (x: number, y: number, r: number): boolean =>
    placedThemes.some((other) => {
      const dx = x - other.x;
      const dy = y - other.y;
      const minDist = r + other.haloRadius + THEME_GAP_MARGIN;
      return dx * dx + dy * dy < minDist * minDist;
    });

  /** 在给定行带宽内，以 `centerX` 为中心左右交替展开候选横向偏移。 */
  const lateralCandidates = (centerX: number, left: number, right: number, step: number): number[] => {
    const xs: number[] = [centerX];
    const span = Math.max(right - left, step);
    const maxSteps = Math.ceil(span / step) + 1;
    for (let k = 1; k <= maxSteps; k += 1) {
      xs.push(centerX + k * step, centerX - k * step);
    }
    return xs.map((x) => Math.round(clamp(left, x, right)));
  };

  /**
   * 换行时的竖向步长。
   *
   * 旧实现用固定的 `168px` 逐档探测（`tier = 1..3` 对这些光环半径本就必定碰撞，
   * 白白空转）。这里改成按「当前行最大光环 + 新星团光环 + 环形间距」现算，
   * 一次即到达可行位置；`rowPitch` 作为最小步长兜底，避免小星团时行距过密。
   */
  const rowPitchOf = (haloRadius: number): number => {
    const rowHaloBottom = placedThemes.reduce(
      (max, t) => Math.max(max, t.haloRadius),
      haloRadius,
    );
    return Math.max(168, Math.round(rowHaloBottom + haloRadius + THEME_GAP_MARGIN));
  };
  let activeRowY = themeTopStart;
  let rowCursorX = padX;

  for (let groupIdx = 0; groupIdx < periodGroupList.length; groupIdx += 1) {
    const themes = periodGroupList[groupIdx]!;
    const groupSpan = themeSpanWidth(themes);
    // 组的时间锚点用组内首个主题时期，保持「时间大致从左到右」
    const anchorMs = parseIsoMs(themes[0]?.period_start ?? null);
    const timeCenterX = timeToX(anchorMs, groupIdx, periodGroupList.length);

    let rowThemesInGroup = 0;
    // 组内首星的锚点：让整组以时间位置为中心铺开，而不是从时间点向右单边生长
    const groupAnchorX = clamp(
      themes.reduce((max, theme) => Math.max(max, themeHaloRadius(theme)), 0) + 48,
      timeCenterX - groupSpan / 2,
      width - (themes.reduce((max, theme) => Math.max(max, themeHaloRadius(theme)), 0) + 48),
    );
    for (const theme of themes) {
      const orbitRadius = themeOrbitRadius(theme);
      const haloRadius = themeHaloRadius(theme);
      const left = haloRadius + 48;
      const right = width - haloRadius - 48;
      // 首颗星落在组左沿，后续依次向右排；超出画布右界时换行
      const desiredX = clamp(
        left,
        rowThemesInGroup === 0
          ? groupAnchorX
          : rowCursorX + haloRadius + THEME_GAP_MARGIN,
        right,
      );

      let cx = desiredX;
      let cy = activeRowY;
      let resolved = false;

      // 先在本组的时间带内横向错列，避免打乱「时间从左到右」的观感
      const lateralStep = Math.max(96, Math.round(haloRadius * 0.9));
      const groupLeft = clamp(left, timeCenterX - groupSpan / 2, right);
      const groupRight = clamp(left, timeCenterX + groupSpan / 2, right);
      for (const candidateX of lateralCandidates(desiredX, groupLeft, groupRight, lateralStep)) {
        if (!collides(candidateX, cy, haloRadius)) {
          cx = candidateX;
          resolved = true;
          break;
        }
      }

      // 组带内放不下时，在当前行整幅画布宽度内左右交替搜索，把横向空间用满
      if (!resolved) {
        for (const candidateX of lateralCandidates(desiredX, left, right, lateralStep)) {
          if (!collides(candidateX, cy, haloRadius)) {
            cx = candidateX;
            resolved = true;
            break;
          }
        }
      }

      // 整行都放不下才另起一行；步长按实际光环直径现算，一次到位再微调
      if (!resolved) {
        const rowHaloBottom = placedThemes.reduce(
          (max, t) => Math.max(max, t.y + t.haloRadius + THEME_GAP_MARGIN),
          activeRowY,
        );
        const rowPitch = rowPitchOf(haloRadius);
        let rowwBottom = activeRowY;
        for (let tier = 0; tier <= 4 && !resolved; tier += 1) {
          cy = Math.round(rowHaloBottom - haloRadius - THEME_GAP_MARGIN + tier * Math.min(rowPitch, 64));
          if (cy <= activeRowY) cy = Math.round(activeRowY + rowPitch * Math.min(1, tier + 1));
          for (const candidateX of lateralCandidates(desiredX, left, right, lateralStep)) {
            if (!collides(candidateX, cy, haloRadius)) {
              cx = candidateX;
              resolved = true;
              rowwBottom = Math.max(rowwBottom, cy);
              break;
            }
          }
        }
        if (resolved) {
          activeRowY = Math.max(activeRowY, rowwBottom);
        } else {
          const maxBottom = Math.max(
            activeRowY,
            ...placedThemes.map((t) => t.y + t.haloRadius + THEME_GAP_MARGIN),
          );
          cy = Math.round(maxBottom + haloRadius + THEME_GAP_MARGIN);
          activeRowY = cy;
          cx = clamp(left, desiredX, right);
          for (const candidateX of lateralCandidates(desiredX, left, right, lateralStep)) {
            if (!collides(candidateX, cy, haloRadius)) {
              cx = candidateX;
              break;
            }
          }
        }
      }

      if (cy > activeRowY) activeRowY = cy;
      rowCursorX = Math.round(cx + haloRadius);
      rowThemesInGroup += 1;

      const detail = hydratedThemes[theme.id];
      const effectiveEventIds = memberIdsOf(theme);
      const unloadedEventIds = effectiveEventIds.filter((id) => !allEventMap.has(id));

      placedThemes.push({
        theme,
        x: Math.round(cx),
        y: Math.round(cy),
        orbitRadius,
        haloRadius,
        totalEventCount: effectiveEventIds.length,
        loadedEventCount: effectiveEventIds.length - unloadedEventIds.length,
        unloadedEventIds,
        unloadedPipCount: Math.min(unloadedEventIds.length, MAX_UNLOADED_PIPS_PER_THEME),
        unloadedCollapsedCount: Math.max(0, unloadedEventIds.length - MAX_UNLOADED_PIPS_PER_THEME),
        unloadedSampled: unloadedEventIds.length > MAX_UNLOADED_PIPS_PER_THEME,
        hydrated: Boolean(detail),
      });
    }

    // 组结束：下一组回到左侧重新铺排的时间锚点行
    rowThemesInGroup = 0;
    rowCursorX = padX;
    if (groupIdx + 1 < periodGroupList.length) {
      const nextThemes = periodGroupList[groupIdx + 1]!;
      const maxHalo = Math.max(...nextThemes.map(themeHaloRadius), 0);
      activeRowY = themeTopStart + Math.round(maxHalo * 0.2);
    }
  }

  /* ------------------------------------------------ 2. 排布主题内事件与虚星点 */
  const placedEventNodes: GraphStarEventNode[] = [];
  const placedEventMap = new Map<string, GraphStarEventNode>();
  const unloadedPips: GraphUnloadedPip[] = [];
  const links: GraphConstellationLink[] = [];

  for (const cluster of placedThemes) {
    const memberIds = memberIdsOf(cluster.theme);
    const loadableIds = memberIds.filter((id) => allEventMap.has(id));
    const unloadedIds = memberIds.filter((id) => !allEventMap.has(id));

    /**
     * 两类成员的半径分工（这是本次修复的核心不变量）：
     * - 已载入真实星：可占多圈，最外圈 = `cluster.orbitRadius`，圈数受光环容量约束；
     * - 未载入抽样点：**恒在 `cluster.orbitRadius` 这一圈**，数量上限
     *   `MAX_UNLOADED_PIPS_PER_THEME`，半径不随成员总数外扩。
     * 两者切向错位半个角，保证虚星点不会压在真实节点上。
     */
    // 圈数按「已载入 + 已抽样虚星点」共同渲染的数量计算，两端共用同一套圈位半径
    const sampledPipCount = Math.min(unloadedIds.length, MAX_UNLOADED_PIPS_PER_THEME);
    const { loadedRingCount, pipRingCount } = memberRings(loadableIds.length, sampledPipCount);
    const ringCount = Math.max(1, loadedRingCount, pipRingCount);
    const ringRadius = (ringIdx: number) => memberRingRadius(cluster.orbitRadius, ringIdx, ringCount);

    /**
     * 把成员星放到指定圈的切向位置上。
     *
     * 「节点落在光环内」主要由环形几何本身保证（最外圈 = `orbitRadius`，
     * 光环 = 最外圈 + 标签余量 + 呼吸量）；这里的二次裁剪只是兜底保险，
     * 防止后续调整半径常量时把节点的 1.1 / 0.88 椭圆拉伸推出光环。
     */
    const place = (ringIdx: number, localIdx: number, ringCount: number, phase: number) => {
      const ring = ringRadius(ringIdx);
      const angle = phase + (localIdx / Math.max(1, ringCount)) * Math.PI * 2;
      const rawX = Math.cos(angle) * ring * 1.1;
      const rawY = Math.sin(angle) * ring * 0.88;
      const rawDist = Math.hypot(rawX, rawY) || 1;
      const limit = Math.max(0, cluster.haloRadius - MEMBER_RING_LABEL_MARGIN);
      const k = rawDist > limit ? limit / rawDist : 1;
      return {
        x: Math.round(clamp(96, cluster.x + rawX * k, width - 96)),
        y: Math.round(cluster.y + rawY * k),
      };
    };

    // 已载入成员：从内圈起逐圈铺开，每圈容量随圈数递减，几十个节点不会压在同一圈上
    const capacityOf = (ringIdx: number) => Math.max(4, MEMBER_RING_CAPACITY - ringIdx);
    const ringStarts: number[] = [];
    {
      let cursor = 0;
      for (let ringIdx = 0; ringIdx < ringCount; ringIdx += 1) {
        ringStarts.push(cursor);
        cursor += capacityOf(ringIdx);
      }
    }
    loadableIds.forEach((eventId, slotIdx) => {
      const entry = allEventMap.get(eventId);
      if (!entry) return;
      let ringIdx = 0;
      while (ringIdx < ringCount - 1 && slotIdx >= ringStarts[ringIdx]! + capacityOf(ringIdx)) {
        ringIdx += 1;
      }
      const localIdx = Math.max(0, slotIdx - ringStarts[ringIdx]!);
      const ringCountHere = Math.max(1, capacityOf(ringIdx));
      // 奇数圈错位半个角，避免径向相邻的两颗星贴在一起
      const phase =
        -Math.PI * 0.65 + (ringIdx % 2 === 0 ? 0 : Math.PI / Math.max(1, ringCountHere));
      const pos = place(ringIdx, localIdx, ringCountHere, phase);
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

    /**
     * 未载入成员：超过上限时只抽样上限个，均匀铺在 `cluster.orbitRadius` 这一圈上。
     * 有已载入邻居时整体错开半个角，避免与真实星重叠；未超上限时按原顺序逐条铺开。
     */
    // 虚星点恒在最外圈（`orbitRadius`）上，数量上限由常量封顶，半径不随总数外扩
    const pipCount = sampledPipCount;
    const pipPhase =
      -Math.PI * 0.65 + (loadableIds.length > 0 ? Math.PI / Math.max(1, pipCount) : 0);
    for (let i = 0; i < pipCount; i += 1) {
      const at = unloadedIds.length > pipCount ? Math.floor((i * unloadedIds.length) / pipCount) : i;
      const eventId = unloadedIds[at];
      if (!eventId) continue;
      const pos = place(ringCount - 1, i, pipCount, pipPhase);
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
  const themeBottomY =
    placedThemes.length > 0
      ? Math.max(...placedThemes.map((t) => t.y + t.haloRadius)) + 28
      : 100;
  const equatorY = placedThemes.length > 0 && unclusteredEvents.length > 0 ? themeBottomY : null;
  const loneTopY = equatorY !== null ? equatorY + 58 : themeBottomY + 24;

  // 独立星带结合时间比例与时间序位平滑铺开，避免密集时段堆叠成过高窄塔
  const loneRowEnds: number[] = [];
  const minLoneGapX = 176;
  const loneRowPitch = 78;
  const loneMinX = 110;
  const loneMaxX = width - 110;
  const loneSpanX = Math.max(240, loneMaxX - loneMinX);

  unclusteredEvents.forEach((event, idx) => {
    const ms = parseIsoMs(event.occurred_start);
    const rawTimeX = timeToX(ms, idx, unclusteredEvents.length);
    const rankRatio =
      unclusteredEvents.length <= 1 ? 0.5 : idx / (unclusteredEvents.length - 1);
    const rankX = loneMinX + rankRatio * loneSpanX;
    const desiredX = clamp(loneMinX, Math.round(rawTimeX * 0.48 + rankX * 0.52), loneMaxX);

    // 优先放入最左侧有空位的行；若所有既有行都拥挤且已达理想行数上限，则向右顺延
    let row = loneRowEnds.findIndex((lastX) => desiredX - lastX >= minLoneGapX);
    if (row === -1 && loneRowEnds.length < maxLoneRows) {
      row = loneRowEnds.length;
    }
    if (row === -1) {
      let bestRow = 0;
      let smallestEnd = Infinity;
      for (let r = 0; r < loneRowEnds.length; r += 1) {
        if (loneRowEnds[r]! < smallestEnd) {
          smallestEnd = loneRowEnds[r]!;
          bestRow = r;
        }
      }
      if (smallestEnd + minLoneGapX <= loneMaxX) {
        row = bestRow;
      } else {
        row = loneRowEnds.length;
      }
    }
    const prevX = loneRowEnds[row];
    const x =
      prevX !== undefined && desiredX - prevX < minLoneGapX
        ? Math.min(loneMaxX, prevX + minLoneGapX)
        : desiredX;
    loneRowEnds[row] = x;
    const y = Math.round(loneTopY + row * loneRowPitch + (idx % 2 === 0 ? 0 : 12));

    const node: GraphStarEventNode = {
      event,
      x: Math.round(clamp(loneMinX, x, loneMaxX)),
      y,
      themeId: null,
      fromThemeDetail: false,
      magnitude: starMagnitude(event.source_count),
    };
    placedEventNodes.push(node);
    placedEventMap.set(event.id, node);
  });

  const loneBottomY =
    unclusteredEvents.length > 0
      ? loneTopY + Math.max(1, loneRowEnds.length) * loneRowPitch + 48
      : themeBottomY + 28;

  // 没有独立事件时，不额外预留底部空白高度（仅保留星团光环自身的外缘）。
  const height = Math.round(
    unclusteredEvents.length > 0
      ? Math.max(520, loneBottomY)
      : Math.max(420, themeBottomY + 20),
  );

  /* ------------------------------------------------ 4. 时间经线刻度 */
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

  const themeMap: Record<string, GraphThemeCluster> = {};
  for (const t of placedThemes) themeMap[t.theme.id] = t;

  const eventMap: Record<string, GraphStarEventNode> = {};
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
    ambientStars: buildAmbientStars(width, height, 96),
    themeMap,
    eventMap,
  };
}

/**
 * 按主题 `period_start` 的自然年月归并出时期索引条目，供画布顶部跳转栏使用。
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
