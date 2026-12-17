/**
 * 记忆星图（`/v1/memory/graph`）单测与状态渲染测试。
 *
 * 覆盖：
 * 1. 路由与 tab 深链（`/memory/graph`、`/memory?tab=graph`）及导航高亮；
 * 2. 时间范围校验、`max_sources` 校验、原对话定位判定与分页回查；
 * 3. 星图确定性空间排布（后端关系唯一真源、跨页未载入事件虚星点与补载转换、主题防碰撞）；
 * 4. 空态、筛选空态、purging、各类接口错误（403/404/422/500）、owner 重建入口与来源原对话定位 UI；
 * 5. API 客户端实际发出的 `/v1/memory/graph*` 路径、参数与方法。
 */
import { createElement as h } from 'react';
import { renderToStaticMarkup } from 'react-dom/server';
import { afterEach, describe, expect, it, vi } from 'vitest';
import { api } from './api';
import { MemoryGraphView, type MemoryGraphViewProps } from './components/MemoryGraphWorkspace';
import { memoryTabFromHref, memoryTabHref } from './components/MemoryPage';
import { activeNavId } from './components/Navigation';
import {
  buildMemoryGraphLayout,
  formatGraphDateRange,
  formatGraphDateTime,
  formatThemePeriod,
  locateSessionMessage,
  MAX_UNLOADED_PIPS_PER_THEME,
  originalSessionHref,
  presetTimeRange,
  resolveOriginalDialogue,
  validateMaxSources,
  validateTimeRange,
} from './memoryGraph';
import { parseRoute, routePath } from './route';
import type {
  ChatMessage,
  MemoryGraphEvent,
  MemoryGraphEventDetail,
  MemoryGraphResponse,
  MemoryGraphSource,
  MemoryGraphTheme,
  MemoryGraphThemeDetail,
} from './types';

/* ==================================================================== 夹具 */

const EVENT_IN_THEME: MemoryGraphEvent = {
  id: 'mge_preset_1',
  node_type: 'event',
  summary: '更新后预设加载失败，一起排查配置问题',
  summary_origin: 'source_compilation',
  visibility: 'subject_private',
  source_visibility: 'subject_private',
  source_window_id: 'win_priv_1',
  occurred_start: '2026-11-12T12:00:00Z',
  occurred_end: '2026-11-12T12:04:00Z',
  source_event_ids: ['turn:shared', 'message:shared'],
  confidence: 0.86,
  source_count: 2,
  source_ids: ['ep_1', 'ep_2'],
};

const EVENT_CROSS_PAGE: MemoryGraphEvent = {
  id: 'mge_preset_2',
  node_type: 'event',
  summary: '整理了预设配置备份方式',
  summary_origin: 'source_compilation',
  visibility: 'subject_private',
  source_visibility: 'subject_private',
  source_window_id: 'win_priv_1',
  occurred_start: '2026-11-14T09:30:00Z',
  occurred_end: '2026-11-14T09:30:00Z',
  source_event_ids: ['turn:other'],
  confidence: null,
  source_count: 1,
  source_ids: ['ep_3'],
};

const EVENT_LONE: MemoryGraphEvent = {
  id: 'mge_park',
  node_type: 'event',
  summary: '周末去公园散步看银杏',
  summary_origin: 'source_compilation',
  visibility: 'subject_private',
  source_visibility: 'subject_private',
  source_window_id: 'win_priv_2',
  occurred_start: '2026-11-15T15:00:00Z',
  occurred_end: '2026-11-15T15:00:00Z',
  source_event_ids: ['turn:park'],
  confidence: 0.92,
  source_count: 1,
  source_ids: ['ep_park'],
};

const THEME_PRESET: MemoryGraphTheme = {
  id: 'mgt_nov_preset',
  node_type: 'theme',
  summary: '这段时间有几件事都提到：预设、配置',
  summary_origin: 'topic_compilation',
  visibility: 'subject_private',
  source_visibility: 'subject_private',
  source_window_id: null,
  period_start: '2026-11-01T00:00:00Z',
  period_end: '2026-12-01T00:00:00Z',
  topic_terms: ['预设', '配置'],
  confidence: 0.3,
  // 含一条在当前分页中的事件 + 一条不在当前分页中的事件
  event_ids: [EVENT_IN_THEME.id, EVENT_CROSS_PAGE.id],
};

const SOURCE_OPENABLE: MemoryGraphSource = {
  source_id: 'ep_1',
  source_kind: 'episode',
  text: '更新后预设加载失败，换回旧预设才恢复。',
  occurred_at: '2026-11-12T12:00:00Z',
  origin: 'user_statement',
  visibility: 'subject_private',
  source_visibility: 'subject_private',
  source_window_id: 'win_priv_1',
  source_message_id: 'msg_101',
  source_event_ids: ['turn:shared'],
  can_open_original: true,
};

const SOURCE_MISSING_WINDOW: MemoryGraphSource = {
  source_id: 'mem_no_win',
  source_kind: 'memory',
  text: '偏好把配置备份存到独立目录。',
  occurred_at: '2026-11-12T12:04:00Z',
  origin: 'model_inference',
  visibility: 'subject_private',
  source_visibility: 'subject_private',
  source_window_id: null,
  source_message_id: 'msg_102',
  source_event_ids: [],
  can_open_original: true,
};

const SOURCE_UNAVAILABLE: MemoryGraphSource = {
  source_id: 'mem_no_orig',
  source_kind: 'memory',
  text: '没有关联聊天消息的一条记忆。',
  occurred_at: '2026-11-15T15:00:00Z',
  origin: 'external_observation',
  visibility: 'subject_private',
  source_visibility: 'subject_private',
  source_window_id: null,
  source_message_id: null,
  source_event_ids: [],
  can_open_original: false,
};

const EVENT_DETAIL: MemoryGraphEventDetail = {
  ...EVENT_IN_THEME,
  sources: [SOURCE_OPENABLE, SOURCE_MISSING_WINDOW, SOURCE_UNAVAILABLE],
};

const THEME_DETAIL: MemoryGraphThemeDetail = {
  ...THEME_PRESET,
  events: [
    EVENT_DETAIL,
    { ...EVENT_CROSS_PAGE, sources: [SOURCE_UNAVAILABLE] },
  ],
};

const GRAPH_READY: MemoryGraphResponse = {
  graph_version: 'memory-graph-v1',
  generated_at: '2026-11-28T10:00:00Z',
  state: 'ready',
  events: [EVENT_IN_THEME, EVENT_LONE],
  themes: [THEME_PRESET],
  unclustered_event_ids: [EVENT_LONE.id],
  total_events: 150,
  total_themes: 1,
  limit: 100,
  offset: 0,
  has_more: true,
};

function baseViewProps(overrides: Partial<MemoryGraphViewProps> = {}): MemoryGraphViewProps {
  return {
    graphState: { status: 'ok', data: GRAPH_READY, error: null },
    viewMode: 'star',
    onViewModeChange: () => undefined,
    plate: 'sky',
    onPlateChange: () => undefined,
    preset: 'all',
    fromInput: '',
    toInput: '',
    rangeError: null,
    hasActiveRangeFilter: false,
    onSelectPreset: () => undefined,
    onFromInputChange: () => undefined,
    onToInputChange: () => undefined,
    onApplyCustomRange: () => undefined,
    onClearRange: () => undefined,
    limit: 100,
    offset: 0,
    onLimitChange: () => undefined,
    onOffsetChange: () => undefined,
    onReload: () => undefined,
    canRebuild: true,
    rebuildOpen: false,
    maxSourcesInput: '10000',
    maxSourcesError: null,
    rebuilding: false,
    rebuildError: null,
    rebuildResult: null,
    onToggleRebuild: () => undefined,
    onMaxSourcesChange: () => undefined,
    onSubmitRebuild: () => undefined,
    onDismissRebuildResult: () => undefined,
    selection: null,
    hydratedThemes: {},
    themeDetail: { status: 'idle', data: null, error: null },
    eventDetail: { status: 'idle', data: null, error: null },
    onSelectTheme: () => undefined,
    onSelectEvent: () => undefined,
    onCloseInspector: () => undefined,
    onRetryTheme: () => undefined,
    onRetryEvent: () => undefined,
    onOpenOriginal: () => undefined,
    ...overrides,
  };
}

function renderView(overrides: Partial<MemoryGraphViewProps> = {}): string {
  return renderToStaticMarkup(h(MemoryGraphView, baseViewProps(overrides)));
}

function chatMsg(id: string, sequence: number, text: string): ChatMessage {
  return {
    schema_version: 'v1',
    message_id: id,
    turn_id: `turn_${sequence}`,
    role: 'user',
    text,
    state: 'completed',
    created_at: `2026-11-12T12:${String(sequence % 60).padStart(2, '0')}:00Z`,
    sequence,
    origin: 'web',
    error_code: null,
    model_label: null,
  };
}

/* ==================================================================== 路由与 Tab */

describe('记忆星图路由与分区深链', () => {
  it('/memory/graph 解析为 memoryGraph 且高亮左侧「记忆」导航', () => {
    expect(parseRoute('/memory/graph')).toEqual({ name: 'memoryGraph' });
    expect(routePath({ name: 'memoryGraph' })).toBe('/memory/graph');
    expect(activeNavId({ name: 'memoryGraph' })).toBe('memory');
  });

  it('记忆页 tab 支持 ?tab=graph 与 /memory/graph', () => {
    expect(memoryTabFromHref('/memory?tab=graph')).toBe('graph');
    expect(memoryTabFromHref('/memory/graph')).toBe('graph');
    expect(memoryTabHref('graph')).toBe('/memory');
    expect(memoryTabFromHref('/memory')).toBe('graph');
  });
});

/* ==================================================================== 校验与格式化 */

describe('时间范围与 max_sources 校验', () => {
  it('空范围合法；from_at 早于 to_at 转为 ISO 8601；相等或倒置拒绝', () => {
    expect(validateTimeRange('', '')).toEqual({ ok: true, fromAt: null, toAt: null });

    const ok = validateTimeRange('2026-11-01T00:00:00Z', '2026-11-10T00:00:00Z');
    expect(ok).toEqual({
      ok: true,
      fromAt: '2026-11-01T00:00:00.000Z',
      toAt: '2026-11-10T00:00:00.000Z',
    });

    const equal = validateTimeRange('2026-11-10T00:00:00Z', '2026-11-10T00:00:00Z');
    expect(equal.ok).toBe(false);

    const reversed = validateTimeRange('2026-11-15T00:00:00Z', '2026-11-10T00:00:00Z');
    expect(reversed.ok).toBe(false);
  });

  it('快捷预设生成有效范围', () => {
    const now = new Date('2026-11-28T12:00:00Z');
    for (const preset of ['all', '7d', '30d', '90d', 'year'] as const) {
      const { fromLocal, toLocal } = presetTimeRange(preset, now);
      expect(validateTimeRange(fromLocal, toLocal).ok).toBe(true);
    }
  });

  it('max_sources 严格限制在 1..10000 整数', () => {
    expect(validateMaxSources('')).toEqual({ ok: true, value: 10_000 });
    expect(validateMaxSources('1')).toEqual({ ok: true, value: 1 });
    expect(validateMaxSources('10000')).toEqual({ ok: true, value: 10_000 });
    expect(validateMaxSources('0').ok).toBe(false);
    expect(validateMaxSources('10001').ok).toBe(false);
    expect(validateMaxSources('-1').ok).toBe(false);
    expect(validateMaxSources('12.5').ok).toBe(false);
    expect(validateMaxSources('abc').ok).toBe(false);
  });

  it('整月主题时期格式化为自然年月', () => {
    expect(formatThemePeriod('2026-11-01T00:00:00Z', '2026-12-01T00:00:00Z')).toBe('2026 年 11 月');
    expect(formatThemePeriod('2026-12-01T00:00:00Z', '2027-01-01T00:00:00Z')).toBe('2026 年 12 月');
  });
});

/* ==================================================================== 原对话定位 */

describe('原对话定位判定与消息回查', () => {
  it('区分可打开、缺会话编号、不可打开三种来源状态', () => {
    expect(resolveOriginalDialogue(SOURCE_OPENABLE)).toEqual({
      status: 'openable',
      sessionId: 'win_priv_1',
      messageId: 'msg_101',
    });
    expect(resolveOriginalDialogue(SOURCE_MISSING_WINDOW)).toEqual({
      status: 'missing_session',
      messageId: 'msg_102',
    });
    expect(resolveOriginalDialogue(SOURCE_UNAVAILABLE)).toEqual({
      status: 'unavailable',
    });
    expect(originalSessionHref('win/1', 'msg#2')).toBe('/s/win%2F1?message=msg%232');
  });

  it('locateSessionMessage 按 before_sequence 翻页找到旧消息并停止多余请求', async () => {
    const calls: Array<{ sessionId: string; limit: number; before?: number | null }> = [];
    const fetchPage = async (sessionId: string, limit: number, before?: number | null) => {
      calls.push({ sessionId, limit, before });
      if (before == null) {
        return {
          messages: [chatMsg('m_3', 3, '第三条'), chatMsg('m_4', 4, '第四条')],
          active_turn: null,
        };
      }
      if (before === 3) {
        return {
          messages: [chatMsg('m_1', 1, '目标原话'), chatMsg('m_2', 2, '第二条')],
          active_turn: null,
        };
      }
      return { messages: [], active_turn: null };
    };

    const result = await locateSessionMessage(fetchPage, 'win_priv_1', 'm_1', {
      pageSize: 2,
      maxPages: 5,
    });
    expect(result.found).toBe(true);
    expect(result.target?.message_id).toBe('m_1');
    expect(result.pagesFetched).toBe(2);
    expect(result.messages.map((m) => m.message_id)).toEqual(['m_1', 'm_2', 'm_3', 'm_4']);
    expect(calls).toEqual([
      { sessionId: 'win_priv_1', limit: 2, before: null },
      { sessionId: 'win_priv_1', limit: 2, before: 3 },
    ]);
  });

  it('到达会话开头仍未命中时返回 found=false 且 hasMoreOlder=false', async () => {
    const result = await locateSessionMessage(
      async () => ({ messages: [chatMsg('m_9', 9, '唯一一条')], active_turn: null }),
      'win_priv_1',
      'm_missing',
      { pageSize: 10, maxPages: 3 },
    );
    expect(result.found).toBe(false);
    expect(result.hasMoreOlder).toBe(false);
    expect(result.pagesFetched).toBe(1);
  });
});

/* ==================================================================== 星图空间排布 */

describe('星图空间排布（后端关系真源）', () => {
  it('按后端 event_ids 建立主题连线，分页外事件标为虚星点，展开补载后转为真实节点', () => {
    const initial = buildMemoryGraphLayout(GRAPH_READY, {});
    expect(initial.themes).toHaveLength(1);
    expect(initial.themes[0]!.unloadedEventIds).toEqual([EVENT_CROSS_PAGE.id]);
    expect(initial.unloadedPips).toHaveLength(1);
    expect(initial.unloadedPips[0]!.eventId).toBe(EVENT_CROSS_PAGE.id);
    // 独立事件不连向任何主题
    expect(initial.eventMap[EVENT_LONE.id]?.themeId).toBeNull();
    expect(initial.links.some((link) => link.eventId === EVENT_LONE.id)).toBe(false);

    // 展开主题详情补载后，虚星点消失并成为真实事件节点
    const hydrated = buildMemoryGraphLayout(GRAPH_READY, {
      [THEME_PRESET.id]: THEME_DETAIL,
    });
    expect(hydrated.unloadedPips).toHaveLength(0);
    expect(hydrated.eventMap[EVENT_CROSS_PAGE.id]?.fromThemeDetail).toBe(true);
    expect(hydrated.eventMap[EVENT_CROSS_PAGE.id]?.themeId).toBe(THEME_PRESET.id);
  });

  it('同时期多个主题自动防碰撞，圆心间距大于两者光环半径之和', () => {
    const themeB: MemoryGraphTheme = {
      ...THEME_PRESET,
      id: 'mgt_nov_second',
      topic_terms: ['散步', '公园'],
      event_ids: ['mge_x1', 'mge_x2'],
    };
    const multi: MemoryGraphResponse = {
      ...GRAPH_READY,
      themes: [THEME_PRESET, themeB],
      total_themes: 2,
    };
    const layout = buildMemoryGraphLayout(multi);
    const [a, b] = layout.themes;
    expect(a && b).toBeTruthy();
    const dist = Math.hypot(a!.x - b!.x, a!.y - b!.y);
    expect(dist).toBeGreaterThanOrEqual(a!.haloRadius + b!.haloRadius);
  });
});

/* ==================================================================== 高密度压测 */

/** 造一个指定时期、指定未载入事件数的主题（事件都不在分页 events 中）。 */
function denseTheme(id: string, periodStart: string, unloaded: number): MemoryGraphTheme {
  const start = new Date(periodStart);
  const end = new Date(start.getTime() + 30 * 86_400_000);
  return {
    id,
    node_type: 'theme',
    summary: `${id} 的主题摘要`,
    summary_origin: 'topic_compilation',
    visibility: 'subject_private',
    source_visibility: 'subject_private',
    source_window_id: `win_${id}`,
    period_start: start.toISOString(),
    period_end: end.toISOString(),
    topic_terms: ['预设', '配置'],
    confidence: 0.4,
    event_ids: Array.from({ length: unloaded }, (_, k) => `${id}_ev_${k}`),
  };
}

function denseGraph(themes: MemoryGraphTheme[]): MemoryGraphResponse {
  return {
    ...GRAPH_READY,
    events: [],
    themes,
    unclustered_event_ids: [],
    total_events: 80_888,
    total_themes: themes.length,
    has_more: true,
  };
}

function minCenterGap(layout: ReturnType<typeof buildMemoryGraphLayout>): number {
  let min = Infinity;
  for (let i = 0; i < layout.themes.length; i += 1) {
    for (let j = i + 1; j < layout.themes.length; j += 1) {
      const a = layout.themes[i]!;
      const b = layout.themes[j]!;
      min = Math.min(min, Math.hypot(a.x - b.x, a.y - b.y) - (a.haloRadius + b.haloRadius));
    }
  }
  return min;
}

describe('星图高密度排布压测', () => {
  it('同一自然月 32 个主题横向错列展开，圆心均不重叠且宽高比接近横卷', () => {
    // 后端同月按 (visibility, source_visibility, source_window_id) 分桶，period_start 完全重合
    const themes = Array.from({ length: 32 }, (_, i) =>
      denseTheme(`mgt_hd_${i}`, '2026-11-01T00:00:00Z', 12),
    );
    const layout = buildMemoryGraphLayout(denseGraph(themes));

    expect(layout.themes).toHaveLength(32);
    // 任意两个主题圆心距 ≥ 两者光环半径之和（含排布时保留的呼吸间距）
    expect(minCenterGap(layout)).toBeGreaterThanOrEqual(0);

    // 横向展开：不是单列（单列时 x 只有一个取值，且高度会远大于宽度）
    const distinctX = new Set(layout.themes.map((t) => t.x)).size;
    expect(distinctX).toBeGreaterThanOrEqual(4);
    expect(layout.width).toBeGreaterThan(2000);
    expect(layout.height).toBeLessThan(layout.width * 2);
    expect(layout.themes.every((t) => t.x >= 0 && t.x <= layout.width)).toBe(true);
    expect(layout.themes.every((t) => t.y >= 0 && t.y <= layout.height)).toBe(true);
  });

  it('单月主题占绝对多数时，同一行把可用横向宽度用满而非退回小偏移竖向堆叠', () => {
    // 这条判据针对旧实现的缺陷：横向偏移只尝试 ±90/±180/±280，小于两圆心最小间距，
    // 于是一行一个地往下摞。这里 28 个同月主题 + 3 个跨月主题正是线上形态。
    const themes = [
      ...Array.from({ length: 28 }, (_, i) => denseTheme(`mgt_dom_${i}`, '2026-11-01T00:00:00Z', 3)),
      denseTheme('mgt_dom_jan', '2026-01-01T00:00:00Z', 3),
      denseTheme('mgt_dom_jun', '2026-06-01T00:00:00Z', 3),
      denseTheme('mgt_dom_prev', '2025-01-01T00:00:00Z', 3),
    ];
    const layout = buildMemoryGraphLayout(denseGraph(themes));
    const perRow = new Map<number, number>();
    for (const cluster of layout.themes) {
      perRow.set(cluster.y, (perRow.get(cluster.y) ?? 0) + 1);
    }
    expect(minCenterGap(layout)).toBeGreaterThanOrEqual(0);
    // 每行至少能排下 6 个星团；退化成小偏移堆叠时每行只有 1~6 个且总行数翻倍
    expect(Math.max(...perRow.values())).toBeGreaterThanOrEqual(6);
    expect(perRow.size).toBeLessThanOrEqual(8);
  });

  it('跨月主题保持时间大致从左到右，极早期孤立时间戳不会把主题挤成局部一列', () => {
    const early = [denseTheme('mgt_early', '2019-03-01T00:00:00Z', 4)];
    const monthly = Array.from({ length: 10 }, (_, i) =>
      denseTheme(`mgt_m_${i}`, `2026-${String(i + 1).padStart(2, '0')}-01T00:00:00Z`, 4),
    );
    const layout = buildMemoryGraphLayout(denseGraph([...early, ...monthly]));

    const byPeriod = [...layout.themes].sort(
      (a, b) => Date.parse(a.theme.period_start!) - Date.parse(b.theme.period_start!),
    );
    // 相邻月份的星团至少有一次 x 是递增的，且最新月份明显晚于最早月份
    const first = byPeriod[0]!;
    const last = byPeriod[byPeriod.length - 1]!;
    expect(last.x).toBeGreaterThan(first.x);
    expect(minCenterGap(layout)).toBeGreaterThanOrEqual(0);
    // 时间经线仍覆盖包含极早期时间戳的完整真实区间（首尾刻度不是被压缩后的伪时间）
    expect(layout.meridians.length).toBeGreaterThan(0);
    const earliestThemeTs = Date.parse(early[0]!.period_start!);
    expect(layout.meridians[0]!.timestamp).toBeLessThanOrEqual(earliestThemeTs + 30 * 86_400_000);
    const latestTheme = byPeriod[byPeriod.length - 1]!;
    expect(layout.meridians[layout.meridians.length - 1]!.timestamp).toBeGreaterThanOrEqual(
      Date.parse(latestTheme.theme.period_start!) - 1,
    );
    expect(layout.meridians[0]!.x).toBeLessThan(layout.meridians[layout.meridians.length - 1]!.x);
  });

  it('单主题 120 个未载入成员只渲染上限内的虚星点，并记录被折叠数量', () => {
    const heavy = denseTheme('mgt_heavy', '2026-11-01T00:00:00Z', 120);
    const layout = buildMemoryGraphLayout(denseGraph([heavy]));
    const cluster = layout.themes[0]!;

    expect(cluster.unloadedEventIds).toHaveLength(120);
    expect(cluster.unloadedSampled).toBe(true);
    expect(cluster.unloadedPipCount).toBe(MAX_UNLOADED_PIPS_PER_THEME);
    expect(cluster.unloadedCollapsedCount).toBe(120 - MAX_UNLOADED_PIPS_PER_THEME);
    expect(layout.unloadedPips).toHaveLength(MAX_UNLOADED_PIPS_PER_THEME);
    // 未载入虚线也随抽样收敛，不再按 120 条逐条绘制
    expect(layout.links.filter((link) => link.unloaded)).toHaveLength(MAX_UNLOADED_PIPS_PER_THEME);

    // 绝对阈值不引用 haloRadius：光环本身由成员数推导，跟着一起放大时会掩盖缺陷。
    // 最外圈只有 orbitRadius ≤ 214，椭圆化 1.1 后不超过 ~236；超过 280 即说明虚星点外扩。
    // 抽样点在各自圈上均匀铺开：任意两点不会几乎重合（12 个点 < 原来 120 个点的挤压程度）
    let minPairDistance = Infinity;
    for (let i = 0; i < layout.unloadedPips.length; i += 1) {
      for (let j = i + 1; j < layout.unloadedPips.length; j += 1) {
        const a = layout.unloadedPips[i]!;
        const b = layout.unloadedPips[j]!;
        minPairDistance = Math.min(minPairDistance, Math.hypot(a.x - b.x, a.y - b.y));
      }
    }
    expect(minPairDistance).toBeGreaterThan(40);
    expect(new Set(layout.unloadedPips.map((p) => p.eventId)).size).toBe(
      MAX_UNLOADED_PIPS_PER_THEME,
    );

    // 回归：虚星点必须留在所属主题光环内。旧实现按「全部 120 条 × 每圈 9 颗」先算坐标再抽样，
    // 外圈会涨到 640px 以上，虚星点飞进邻近星团、甚至出现负坐标被顶部裁切。
    const pipRadii = layout.unloadedPips.map((pip) => Math.hypot(pip.x - cluster.x, pip.y - cluster.y));
    expect(Math.max(...pipRadii)).toBeLessThanOrEqual(cluster.haloRadius);
    // 与光环无关的绝对上限：虚星点不得随成员总数外扩到外圈之外
    expect(Math.max(...pipRadii)).toBeLessThanOrEqual(280);
    for (const pip of layout.unloadedPips) {
      expect(pip.x).toBeGreaterThan(0);
      expect(pip.y).toBeGreaterThan(36);
      expect(pip.y).toBeLessThan(layout.height);
      // 归一化椭圆半径（扣除排布的 1.1 / 0.88 拉伸）仍在轨道圈附近
      const normR = Math.hypot((pip.x - cluster.x) / 1.1, (pip.y - cluster.y) / 0.88);
      expect(normR).toBeLessThanOrEqual(cluster.orbitRadius + 24);
    }
    // 所有节点（本用例只有虚星点）都在画布安全区内
    for (const node of layout.events.concat()) {
      expect(node.x).toBeGreaterThan(0);
      expect(node.y).toBeGreaterThan(36);
      expect(node.y).toBeLessThan(layout.height);
    }
  });

  it('120 个已载入成员时实心星也落在光环内，且不越出画布上沿', () => {
    const heavy = denseTheme('mgt_loaded', '2026-11-01T00:00:00Z', 120);
    const events: MemoryGraphEvent[] = heavy.event_ids.map((id) => ({
      ...EVENT_IN_THEME,
      id,
      summary: `成员 ${id}`,
      occurred_start: '2026-11-12T12:00:00Z',
    }));
    const layout = buildMemoryGraphLayout({
      ...denseGraph([heavy]),
      events,
    });
    const cluster = layout.themes[0]!;
    expect(layout.events).toHaveLength(120);
    expect(layout.unloadedPips).toHaveLength(0);

    const radii = layout.events.map((n) => Math.hypot(n.x - cluster.x, n.y - cluster.y));
    expect(Math.max(...radii)).toBeLessThanOrEqual(cluster.haloRadius);
    for (const node of layout.events) {
      expect(node.x).toBeGreaterThan(0);
      expect(node.y).toBeGreaterThan(36);
    }
    // 同时校验「多圈」确实生效：120 颗实心星不能全压在一圈上
    expect(new Set(radii.map((r) => Math.round(r / 10))).size).toBeGreaterThanOrEqual(3);
  });

  it('大主题展开 40+ 已载入成员后，不与同月邻近主题的光环重叠', () => {
    // 同一时期组（period_start 相同）的三个主题：后端按可见性/窗口分桶时会这样拆开
    const big = denseTheme('mgt_big', '2026-11-01T00:00:00Z', 120);
    const siblingA = denseTheme('mgt_sib_a', '2026-11-01T00:00:00Z', 60);
    const siblingB = denseTheme('mgt_sib_b', '2026-11-01T00:00:00Z', 60);

    // 大主题的 45 个成员走主题详情补载（hydratedThemes），不在当前分页 events 里
    const hydratedEvents: MemoryGraphEventDetail[] = big.event_ids.slice(0, 45).map((id) => ({
      ...EVENT_IN_THEME,
      id,
      summary: `补载成员 ${id}`,
      sources: [SOURCE_OPENABLE],
    }));
    const layout = buildMemoryGraphLayout(
      { ...denseGraph([big, siblingA, siblingB]) },
      { [big.id]: { ...big, events: hydratedEvents } },
    );

    const bigCluster = layout.themeMap[big.id]!;
    const bigEvents = layout.events.filter((node) => node.themeId === big.id);
    expect(bigEvents).toHaveLength(45);
    expect(bigEvents.every((node) => node.fromThemeDetail)).toBe(true);

    // 40+ 成员全部完整渲染且都落在自己主题的光环内
    for (const node of bigEvents) {
      expect(Math.hypot(node.x - bigCluster.x, node.y - bigCluster.y)).toBeLessThanOrEqual(
        bigCluster.haloRadius,
      );
      expect(node.x).toBeGreaterThan(0);
      expect(node.y).toBeGreaterThan(36);
      expect(node.y).toBeLessThan(layout.height);
    }

    // 任意事件节点都不会落进其他主题的光环范围
    for (const node of layout.events) {
      for (const cluster of layout.themes) {
        if (cluster.theme.id === node.themeId) continue;
        expect(Math.hypot(node.x - cluster.x, node.y - cluster.y)).toBeGreaterThanOrEqual(
          cluster.haloRadius,
        );
      }
    }
    // 主题之间本身仍保持防碰撞不变量
    expect(minCenterGap(layout)).toBeGreaterThanOrEqual(0);
  });

  it('高密度多主题混合场景下，任意节点都不越出自身光环、不越出画布上沿', () => {
    const themes = Array.from({ length: 18 }, (_, i) =>
      denseTheme(`mgt_mix_${i}`, `2026-${String((i % 6) + 1).padStart(2, '0')}-01T00:00:00Z`, 120),
    );
    // 每 3 个主题补载前 40 个成员，制造「虚实混排 + 多圈」的真实形态
    const events: MemoryGraphEvent[] = [];
    for (let i = 0; i < themes.length; i += 3) {
      for (const id of themes[i]!.event_ids.slice(0, 40)) {
        events.push({ ...EVENT_IN_THEME, id, summary: `成员 ${id}` });
      }
    }
    const layout = buildMemoryGraphLayout({ ...denseGraph(themes), events });

    const allNodes = [
      ...layout.events.map((n) => ({ x: n.x, y: n.y, themeId: n.themeId as string })),
      ...layout.unloadedPips.map((p) => ({ x: p.x, y: p.y, themeId: p.themeId })),
    ];
    expect(allNodes.length).toBeGreaterThan(200);
    for (const node of allNodes) {
      const cluster = layout.themeMap[node.themeId]!;
      expect(Math.hypot(node.x - cluster.x, node.y - cluster.y)).toBeLessThanOrEqual(
        cluster.haloRadius,
      );
      expect(node.x).toBeGreaterThan(0);
      expect(node.y).toBeGreaterThan(36);
    }
    expect(minCenterGap(layout)).toBeGreaterThanOrEqual(0);
  });

  it('未超过上限的小主题仍逐条渲染虚星点（单测夹具的 1 条跨页事件保持一对一）', () => {
    const layout = buildMemoryGraphLayout(GRAPH_READY);
    const cluster = layout.themes[0]!;
    expect(cluster.unloadedSampled).toBe(false);
    expect(cluster.unloadedPipCount).toBe(1);
    expect(cluster.unloadedCollapsedCount).toBe(0);
    expect(layout.unloadedPips.map((p) => p.eventId)).toEqual([EVENT_CROSS_PAGE.id]);
  });

  it('已载入成员较多时按多圈错位展开，不再全部压在同一圈上', () => {
    const manyIds = Array.from({ length: 40 }, (_, i) => `mge_many_${i}`);
    const theme: MemoryGraphTheme = { ...THEME_PRESET, id: 'mgt_many', event_ids: manyIds };
    const events: MemoryGraphEvent[] = manyIds.map((id, i) => ({
      ...EVENT_IN_THEME,
      id,
      summary: `成员事件 ${i}`,
      occurred_start: `2026-11-${String((i % 28) + 1).padStart(2, '0')}T12:00:00Z`,
    }));
    const layout = buildMemoryGraphLayout({
      ...GRAPH_READY,
      events,
      themes: [theme],
      unclustered_event_ids: [],
      total_themes: 1,
    });
    const cluster = layout.themes[0]!;
    const radii = layout.events.map((node) =>
      Math.round(Math.hypot((node.x - cluster.x) / 1.1, (node.y - cluster.y) / 0.88)),
    );
    const rings = new Set(radii.map((r) => Math.round(r / 10)));
    expect(layout.events).toHaveLength(40);
    expect(rings.size).toBeGreaterThanOrEqual(4);
  });

  it('没有独立事件时不额外预留底部空白，有独立事件时赤道仍分隔星带', () => {
    const noLone = buildMemoryGraphLayout(denseGraph([denseTheme('mgt_a', '2026-11-01T00:00:00Z', 3)]));
    expect(noLone.equatorY).toBeNull();
    const deepest = Math.max(...noLone.themes.map((t) => t.y + t.haloRadius));
    expect(noLone.height - deepest).toBeLessThanOrEqual(64);

    const withLone = buildMemoryGraphLayout(GRAPH_READY);
    expect(withLone.equatorY).not.toBeNull();
    expect(withLone.eventMap[EVENT_LONE.id]!.y).toBeGreaterThan(withLone.equatorY!);
  });

  it('时期索引按自然年月归并主题并给出星域重心', () => {
    const themes = [
      ...Array.from({ length: 3 }, (_, i) => denseTheme(`mgt_nov_${i}`, '2026-11-01T00:00:00Z', 6)),
      ...Array.from({ length: 2 }, (_, i) => denseTheme(`mgt_dec_${i}`, '2026-12-01T00:00:00Z', 6)),
    ];
    const layout = buildMemoryGraphLayout(denseGraph(themes));
    expect(layout.periods.map((p) => p.label)).toEqual(['2026 年 11 月', '2026 年 12 月']);
    expect(layout.periods.map((p) => p.themeCount)).toEqual([3, 2]);
    for (const entry of layout.periods) {
      const members = layout.themes.filter((t) => entry.themeIds.includes(t.theme.id));
      expect(entry.x).toBe(Math.round(members.reduce((s, t) => s + t.x, 0) / members.length));
    }
  });
});

/* ==================================================================== 状态与视图渲染 */

describe('记忆星图界面状态渲染', () => {
  it('purging 状态展示专用清理提示，不混成空态', () => {
    const html = renderView({
      graphState: {
        status: 'ok',
        data: {
          graph_version: 'memory-graph-v1',
          generated_at: null,
          state: 'purging',
          events: [],
          themes: [],
          unclustered_event_ids: [],
          total_events: 0,
          total_themes: 0,
          limit: 100,
          offset: 0,
          has_more: false,
        },
        error: null,
      },
    });
    expect(html).toContain('data-testid="mg-purging"');
    expect(html).toContain('记忆正在清理中');
    expect(html).not.toContain('data-testid="mg-empty"');
    expect(html).not.toContain('当前还没有可展示的记忆星图');
  });

  it('真为空态与时间筛选空态区分文案与操作', () => {
    const emptyData: MemoryGraphResponse = {
      ...GRAPH_READY,
      events: [],
      themes: [],
      unclustered_event_ids: [],
      total_events: 0,
      total_themes: 0,
      has_more: false,
    };

    const rawEmpty = renderView({
      graphState: { status: 'ok', data: emptyData, error: null },
      hasActiveRangeFilter: false,
    });
    expect(rawEmpty).toContain('data-testid="mg-empty"');
    expect(rawEmpty).toContain('立即重建星图');
    expect(rawEmpty).not.toContain('data-testid="mg-filtered-empty"');

    const filteredEmpty = renderView({
      graphState: { status: 'ok', data: emptyData, error: null },
      hasActiveRangeFilter: true,
    });
    expect(filteredEmpty).toContain('data-testid="mg-filtered-empty"');
    expect(filteredEmpty).toContain('清除时间筛选');
    expect(filteredEmpty).not.toContain('data-testid="mg-empty"');
  });

  it('接口错误区分可重试的 500 与不可重试的 403 改密闸', () => {
    const serverErr = renderView({
      graphState: {
        status: 'error',
        data: null,
        error: {
          code: 'internal',
          reason: '服务端内部错误',
          hint: '',
          retriable: true,
          detail: null,
          traceId: 'trace-500',
        },
      },
    });
    expect(serverErr).toContain('data-testid="mg-error"');
    expect(serverErr).toContain('trace：trace-500');
    expect(serverErr).toContain('data-testid="mg-retry"');

    const gateErr = renderView({
      graphState: {
        status: 'error',
        data: null,
        error: {
          code: 'forbidden',
          reason: '首次登录必须先修改密码',
          hint: '',
          retriable: false,
          detail: 'must_change_password',
          traceId: null,
        },
      },
    });
    expect(gateErr).toContain('href="/settings/account"');
    expect(gateErr).not.toContain('data-testid="mg-retry"');
  });

  it('展开主题详情呈现跨页补载事件；展开事件详情区分三种原对话定位状态', () => {
    const themeHtml = renderView({
      selection: { kind: 'theme', themeId: THEME_PRESET.id },
      hydratedThemes: { [THEME_PRESET.id]: THEME_DETAIL },
      themeDetail: { status: 'ok', data: THEME_DETAIL, error: null },
    });
    expect(themeHtml).toContain('data-testid="mg-theme-inspector"');
    expect(themeHtml).toContain(EVENT_CROSS_PAGE.summary);
    expect(themeHtml).toContain('跨页补载');

    const eventHtml = renderView({
      selection: { kind: 'event', eventId: EVENT_IN_THEME.id, fromThemeId: THEME_PRESET.id },
      eventDetail: { status: 'ok', data: EVENT_DETAIL, error: null },
    });
    expect(eventHtml).toContain('data-testid="mg-event-inspector"');
    expect(eventHtml).toContain('data-testid="mg-back-to-theme"');
    expect(eventHtml).toContain('data-testid="mg-locate-original"');
    expect(eventHtml).toContain('data-testid="mg-original-missing-window"');
    expect(eventHtml).toContain('data-testid="mg-original-unavailable"');
    expect(eventHtml).toContain('模型推测 · 非事实');
  });

  it('手动重建入口按 owner 权限显隐，重建回执展示完整统计字段', () => {
    const ownerHtml = renderView({
      canRebuild: true,
      rebuildResult: {
        graph_version: 'memory-graph-v1',
        state: 'ready',
        events: 12,
        themes: 3,
        sources: 25,
        skipped_sources: 2,
        built_at: '2026-11-28T11:00:00Z',
      },
    });
    expect(ownerHtml).toContain('data-testid="mg-rebuild-toggle"');
    expect(ownerHtml).toContain('data-testid="mg-rebuild-result"');
    expect(ownerHtml).toContain('3 个主题');
    expect(ownerHtml).toContain('12 件事件');
    expect(ownerHtml).toContain('处理 25 条来源');
    expect(ownerHtml).toContain('跳过 2 条');

    const memberHtml = renderView({ canRebuild: false });
    expect(memberHtml).not.toContain('data-testid="mg-rebuild-toggle"');
  });

  it('分页控件与脉络清单视图正确反映 has_more 与 offset', () => {
    const listHtml = renderView({ viewMode: 'list', limit: 100, offset: 0 });
    expect(listHtml).toContain('data-testid="mg-atlas-list"');
    expect(listHtml).toContain('显示事件 1–2 / 共 150 件');
    expect(listHtml).toContain('第 1 / 2 页');
    expect(listHtml).toMatch(/data-testid="mg-prev-page"[^>]*disabled/);
    expect(listHtml).not.toMatch(/data-testid="mg-next-page"[^>]*disabled/);
  });

  it('分页条提供首页/末页与页码直达跳转，首末页按钮边界禁用正确', () => {
    const first = renderView({ limit: 100, offset: 0 });
    expect(first).toContain('data-testid="mg-first-page"');
    expect(first).toContain('data-testid="mg-last-page"');
    expect(first).toContain('data-testid="mg-page-jump-input"');
    expect(first).toContain('data-testid="mg-page-jump-submit"');
    expect(first).toMatch(/data-testid="mg-first-page"[^>]*disabled/);
    expect(first).not.toMatch(/data-testid="mg-last-page"[^>]*disabled/);

    const last = renderView({ limit: 100, offset: 100 });
    expect(last).toContain('第 2 / 2 页');
    expect(last).toMatch(/data-testid="mg-last-page"[^>]*disabled/);
    expect(last).not.toMatch(/data-testid="mg-first-page"[^>]*disabled/);
    // 只有一页时不渲染跳转表单
    const single = renderView({
      graphState: {
        status: 'ok',
        data: { ...GRAPH_READY, total_events: 2, has_more: false },
        error: null,
      },
    });
    expect(single).not.toContain('data-testid="mg-page-jump-input"');
  });

  it('多主题时渲染时期索引条，单主题时不出现', () => {
    const single = renderView();
    expect(single).not.toContain('data-testid="mg-period-index"');

    const themes: MemoryGraphTheme[] = [
      denseTheme('mgt_idx_nov_a', '2026-11-01T00:00:00Z', 6),
      denseTheme('mgt_idx_nov_b', '2026-11-01T00:00:00Z', 6),
      denseTheme('mgt_idx_dec', '2026-12-01T00:00:00Z', 6),
      denseTheme('mgt_idx_jan', '2027-01-01T00:00:00Z', 6),
    ];
    const html = renderView({
      graphState: { status: 'ok', data: denseGraph(themes), error: null },
    });
    expect(html).toContain('data-testid="mg-period-index"');
    const jumps = html.match(/data-testid="mg-period-jump"/g) ?? [];
    expect(jumps).toHaveLength(3);
    expect(html).toContain('2026 年 11 月');
    expect(html).toContain('2026 年 12 月');
    expect(html).toContain('2027 年 1 月');
    // 同月两个主题归并为一组，计数为 2
    expect(html).toMatch(/>2026 年 11 月<span class="mg-period-index__count">2<\/span>/);
    // 索引条只做视图定位，不改变后端归属：这两个主题仍是各自独立的星团
    expect((html.match(/data-testid="mg-theme-node"/g) ?? [])).toHaveLength(4);
    // 多主题（>=4）同时渲染主题速查输入框、雷达小地图与展开画布开关
    expect(html).toContain('data-testid="mg-theme-search"');
    expect(html).toContain('data-testid="mg-minimap"');
    expect(html).toContain('data-testid="mg-expand-canvas"');
  });
});

/* ==================================================================== API 客户端 */

describe('api.ts 记忆星图端点参数接线', () => {
  afterEach(() => {
    vi.restoreAllMocks();
  });

  it('memoryGraph / memoryGraphEvent / memoryGraphTheme / rebuildMemoryGraph 发送准确路径与参数', async () => {
    const calls: Array<{ url: string; init?: RequestInit }> = [];
    vi.stubGlobal(
      'fetch',
      vi.fn(async (input: RequestInfo | URL, init?: RequestInit) => {
        calls.push({ url: String(input), init });
        return new Response(JSON.stringify({ ok: true }), {
          status: 200,
          headers: { 'Content-Type': 'application/json' },
        });
      }),
    );

    await api.memoryGraph({
      from_at: '2026-11-01T00:00:00.000Z',
      to_at: '2026-11-30T00:00:00.000Z',
      limit: 50,
      offset: 100,
    });
    await api.memoryGraphEvent('mge_abc/1');
    await api.memoryGraphTheme('mgt_xyz/2');
    await api.rebuildMemoryGraph({ max_sources: 2000 });

    expect(calls[0]?.url).toBe(
      '/v1/memory/graph?from_at=2026-11-01T00%3A00%3A00.000Z&to_at=2026-11-30T00%3A00%3A00.000Z&limit=50&offset=100',
    );
    expect(calls[1]?.url).toBe('/v1/memory/graph/events/mge_abc%2F1');
    expect(calls[2]?.url).toBe('/v1/memory/graph/themes/mgt_xyz%2F2');
    expect(calls[3]?.url).toBe('/v1/memory/graph/rebuild');
    expect(calls[3]?.init?.method).toBe('POST');
    expect(calls[3]?.init?.body).toBe('{"max_sources":2000}');
  });
});

it('经历的提及日期不会被格式化成午夜或整月主题', () => {
  expect(formatGraphDateTime('2026-06-04')).toBe('2026-06-04');
  expect(formatGraphDateRange('2026-06-04', '2026-06-04')).toBe('2026-06-04');
  expect(formatThemePeriod('2026-06-01', '2026-07-01')).toBe('2026-06-01 – 2026-07-01');
  expect(formatGraphDateTime('2026-06-04T01:42:00Z')).toMatch(/\d\d:42/);
});
