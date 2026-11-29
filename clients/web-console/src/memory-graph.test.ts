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
  formatThemePeriod,
  locateSessionMessage,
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
    expect(memoryTabHref('graph')).toBe('/memory?tab=graph');
    expect(memoryTabFromHref('/memory')).toBe('content');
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
