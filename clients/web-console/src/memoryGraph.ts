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
  equatorY: number | null;
  ambientStars: GraphAmbientStar[];
  themeMap: Record<string, GraphThemeCluster>;
  eventMap: Record<string, GraphStarEventNode>;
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
  const width = Math.round(
    clamp(
      1060,
      Math.max(
        graph.themes.length * 410 + 360,
        lonePerRow * 185 + 320,
      ),
      2100,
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
  const sortedThemes = [...graph.themes].sort((a, b) => {
    const am = parseIsoMs(a.period_start) ?? 0;
    const bm = parseIsoMs(b.period_start) ?? 0;
    return am - bm || a.id.localeCompare(b.id);
  });

  const themeTopStart = 188;
  const placedThemes: GraphThemeCluster[] = [];

  for (let idx = 0; idx < sortedThemes.length; idx += 1) {
    const theme = sortedThemes[idx]!;
    const detail = hydratedThemes[theme.id];
    const effectiveEventIds = detail ? detail.event_ids : theme.event_ids;
    const count = Math.max(1, effectiveEventIds.length);
    // 给主题核心卡片留足呼吸半径，确保环绕星体与标签绝不遮挡主题卡片
    const orbitRadius = Math.round(clamp(124, 108 + count * 10, 174));
    const haloRadius = orbitRadius + 46;

    const startMs = parseIsoMs(theme.period_start);
    const endMs = parseIsoMs(theme.period_end);
    const centerMs =
      startMs !== null && endMs !== null ? (startMs + endMs) / 2 : startMs ?? endMs;
    const desiredX = clamp(
      haloRadius + 48,
      timeToX(centerMs, idx, sortedThemes.length),
      width - haloRadius - 48,
    );

    let cx = desiredX;
    let cy = themeTopStart + Math.round(haloRadius * 0.2);
    const margin = 48;

    const collides = (x: number, y: number, r: number) =>
      placedThemes.some((other) => {
        const dx = x - other.x;
        const dy = y - other.y;
        const minDist = r + other.haloRadius + margin;
        return dx * dx + dy * dy < minDist * minDist;
      });

    if (collides(cx, cy, haloRadius)) {
      let resolved = false;
      const yStep = 76;
      for (let tier = 0; tier < 14 && !resolved; tier += 1) {
        const candidateY = themeTopStart + Math.round(haloRadius * 0.2) + tier * yStep;
        for (const dx of [0, -90, 90, -180, 180, -280, 280]) {
          const candidateX = clamp(haloRadius + 48, desiredX + dx, width - haloRadius - 48);
          if (!collides(candidateX, candidateY, haloRadius)) {
            cx = candidateX;
            cy = candidateY;
            resolved = true;
            break;
          }
        }
      }
      if (!resolved) {
        const maxBottom = Math.max(...placedThemes.map((t) => t.y + t.haloRadius), themeTopStart);
        cy = maxBottom + haloRadius + margin;
      }
    }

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
      hydrated: Boolean(detail),
    });
  }

  /* ------------------------------------------------ 2. 排布主题内事件与虚星点 */
  const placedEventNodes: GraphStarEventNode[] = [];
  const placedEventMap = new Map<string, GraphStarEventNode>();
  const unloadedPips: GraphUnloadedPip[] = [];
  const links: GraphConstellationLink[] = [];

  for (const cluster of placedThemes) {
    const detail = hydratedThemes[cluster.theme.id];
    const memberIds = detail ? detail.event_ids : cluster.theme.event_ids;
    const total = memberIds.length;

    memberIds.forEach((eventId, slotIdx) => {
      const ring = total > 8 && slotIdx % 2 === 1 ? cluster.orbitRadius + 36 : cluster.orbitRadius;
      // 偏移起始角避开正上方与正下方过紧的竖向叠字，同时保持均匀环列
      const angle = -Math.PI * 0.65 + (slotIdx / Math.max(1, total)) * Math.PI * 2;
      const ex = Math.round(clamp(96, cluster.x + Math.cos(angle) * ring * 1.1, width - 96));
      const ey = Math.round(cluster.y + Math.sin(angle) * ring * 0.88);

      const entry = allEventMap.get(eventId);
      if (entry) {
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
        } else {
          const node: GraphStarEventNode = {
            event: entry.event,
            x: ex,
            y: ey,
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
            x2: ex,
            y2: ey,
            unloaded: false,
          });
        }
      } else {
        unloadedPips.push({
          eventId,
          themeId: cluster.theme.id,
          x: ex,
          y: ey,
        });
        links.push({
          themeId: cluster.theme.id,
          eventId,
          x1: cluster.x,
          y1: cluster.y,
          x2: ex,
          y2: ey,
          unloaded: true,
        });
      }
    });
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

  const height = Math.round(Math.max(520, themeBottomY + 20, loneBottomY));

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

  return {
    width,
    height,
    themes: placedThemes,
    events: placedEventNodes,
    unloadedPips,
    links,
    meridians,
    equatorY,
    ambientStars: buildAmbientStars(width, height, 96),
    themeMap,
    eventMap,
  };
}
