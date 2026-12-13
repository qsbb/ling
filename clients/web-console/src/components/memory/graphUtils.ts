import type { ExplainedError } from '../../errors';
import {
  formatThemePeriod,
  MEMORY_GRAPH_MAX_SOURCES_MAX,
  MEMORY_GRAPH_MAX_SOURCES_MIN,
  type GraphThemeCluster,
  type MemoryGraphLayout,
  type TimeRangePreset,
} from '../../memoryGraph';
import type {
  MemoryGraphEvent,
  MemoryGraphEventDetail,
  MemoryGraphResponse,
  MemoryGraphTheme,
  MemoryGraphThemeDetail,
} from '../../types';
import type { DetailSectionState } from '../MemoryGraphInspector';

export type GraphLoadState =
  | { status: 'loading'; data: MemoryGraphResponse | null; error: null }
  | { status: 'ok'; data: MemoryGraphResponse; error: null }
  | { status: 'error'; data: MemoryGraphResponse | null; error: ExplainedError };

export type GraphSelection =
  | { kind: 'theme'; themeId: string }
  | { kind: 'event'; eventId: string; fromThemeId: string | null }
  | null;

export interface GraphErrorCopy {
  title: string;
  detail: string;
  retryable: boolean;
  needsPasswordChange: boolean;
}

export const IDLE_THEME_DETAIL: DetailSectionState<MemoryGraphThemeDetail> = {
  status: 'idle',
  data: null,
  error: null,
};

export const IDLE_EVENT_DETAIL: DetailSectionState<MemoryGraphEventDetail> = {
  status: 'idle',
  data: null,
  error: null,
};

export const PRESET_OPTIONS: Array<{ id: Exclude<TimeRangePreset, 'custom'>; label: string }> = [
  { id: 'all', label: '全部时间' },
  { id: '7d', label: '近 7 天' },
  { id: '30d', label: '近 30 天' },
  { id: '90d', label: '近 90 天' },
  { id: 'year', label: '今年' },
];

export function graphErrorCopy(error: ExplainedError | null): GraphErrorCopy {
  if (!error) {
    return {
      title: '记忆星图读取失败',
      detail: '请求未能完成，请稍后重试。',
      retryable: true,
      needsPasswordChange: false,
    };
  }
  if (error.code === 'forbidden') {
    if (error.detail === 'must_change_password') {
      return {
        title: '当前账号需要先修改初始密码',
        detail: '请先前往「设置 → 账号」完成密码修改，再返回查看记忆星图。',
        retryable: false,
        needsPasswordChange: true,
      };
    }
    return {
      title: '当前账号无权读取记忆星图',
      detail: '该功能按当前登录账号授权，重试不会改变权限结果。',
      retryable: false,
      needsPasswordChange: false,
    };
  }
  if (error.code === 'invalid_request') {
    return {
      title: '筛选参数无效',
      detail: error.reason || '请检查开始时间、结束时间与分页参数（开始时间必须早于结束时间）。',
      retryable: false,
      needsPasswordChange: false,
    };
  }
  if (error.code === 'internal') {
    return {
      title: '服务端读取星图时发生内部错误',
      detail: '这不是你的数据丢失，而是服务端异常，可以直接重试。',
      retryable: true,
      needsPasswordChange: false,
    };
  }
  if (error.code === 'network_error') {
    return {
      title: '无法连接服务端',
      detail: '请求未到达后端，请确认网络或 Ling 后端运行正常后重试。',
      retryable: true,
      needsPasswordChange: false,
    };
  }
  return {
    title: '记忆星图读取失败',
    detail: error.reason || '请稍后重试。',
    retryable: error.retriable,
    needsPasswordChange: false,
  };
}

export function rebuildErrorCopy(
  error: ExplainedError | null,
): { title: string; detail: string; retryable: boolean } {
  if (!error) return { title: '重建失败', detail: '请稍后重试。', retryable: true };
  if (error.code === 'forbidden') {
    return {
      title: '仅所有者可执行重建',
      detail: '重新整理记忆星图需要所有者权限，当前账号无权操作。',
      retryable: false,
    };
  }
  if (error.code === 'invalid_request') {
    return {
      title: '重建参数无效',
      detail: `请输入 ${MEMORY_GRAPH_MAX_SOURCES_MIN} 到 ${MEMORY_GRAPH_MAX_SOURCES_MAX} 之间的整数。`,
      retryable: false,
    };
  }
  return {
    title: '手动重建星图失败',
    detail: error.reason || '请稍后重试。',
    retryable: error.retriable,
  };
}

export function filterMatchedThemes(
  layout: MemoryGraphLayout | null,
  themeQuery: string,
): GraphThemeCluster[] {
  const q = themeQuery.trim().toLowerCase();
  if (!q || !layout) return [];
  return layout.themes.filter((cluster) => {
    const hay = [
      cluster.theme.summary,
      ...cluster.theme.topic_terms,
      formatThemePeriod(cluster.theme.period_start, cluster.theme.period_end),
    ]
      .join(' ')
      .toLowerCase();
    return hay.includes(q);
  });
}

export function collectUnclusteredEvents(data: MemoryGraphResponse | null): MemoryGraphEvent[] {
  if (!data) return [];
  const set = new Set(data.unclustered_event_ids);
  const themed = new Set(data.themes.flatMap((t) => t.event_ids));
  return data.events.filter((ev) => set.has(ev.id) || !themed.has(ev.id));
}

export function findSummaryTheme(
  data: MemoryGraphResponse | null,
  selection: GraphSelection,
): MemoryGraphTheme | null {
  if (selection?.kind !== 'theme' || !data) return null;
  return data.themes.find((t) => t.id === selection.themeId) ?? null;
}

export function findSummaryEvent(
  data: MemoryGraphResponse | null,
  hydratedThemes: Record<string, MemoryGraphThemeDetail>,
  selection: GraphSelection,
): MemoryGraphEvent | null {
  if (selection?.kind !== 'event') return null;
  const fromPage = data?.events.find((e) => e.id === selection.eventId);
  if (fromPage) return fromPage;
  for (const detail of Object.values(hydratedThemes)) {
    const found = detail.events.find((e) => e.id === selection.eventId);
    if (found) return found;
  }
  return null;
}

function sameIds(before: string[], after: string[]): boolean {
  return before.length === after.length && before.every((id, i) => id === after[i]);
}

export function sameGraphEvent(before: MemoryGraphEvent, after: MemoryGraphEvent): boolean {
  return before.id === after.id && before.summary === after.summary &&
    before.visibility === after.visibility && before.source_visibility === after.source_visibility &&
    before.source_window_id === after.source_window_id && before.source_count === after.source_count &&
    before.occurred_start === after.occurred_start && before.occurred_end === after.occurred_end &&
    sameIds(before.source_ids, after.source_ids) && sameIds(before.source_event_ids, after.source_event_ids);
}

// A member removed by a later authorization check must not reappear as an
// independent event. Compare the overlapping page, not just the theme count.
export function sameGraphTheme(
  before: MemoryGraphTheme, after: MemoryGraphThemeDetail, page: MemoryGraphEvent[],
): boolean {
  if (before.id !== after.id || before.summary !== after.summary ||
      before.visibility !== after.visibility || before.source_visibility !== after.source_visibility ||
      before.source_window_id !== after.source_window_id ||
      !sameIds(before.topic_terms, after.topic_terms) || !sameIds(before.event_ids, after.event_ids) ||
      !sameIds(after.event_ids, after.events.map(event => event.id))) return false;
  const current = new Map(page.map(event => [event.id, event]));
  return after.events.every(event => {
    const original = current.get(event.id);
    return !original || sameGraphEvent(original, event);
  });
}

export function computeGraphPagination(
  data: MemoryGraphResponse | null,
  limit: number,
  offset: number,
) {
  const totalEvents = data?.total_events ?? 0;
  const totalThemes = data?.total_themes ?? 0;
  const pageCount = Math.max(1, Math.ceil(totalEvents / Math.max(1, limit)));
  const currentPage = Math.floor(offset / Math.max(1, limit)) + 1;
  const rangeStart = data && data.events.length > 0 ? offset + 1 : 0;
  const rangeEnd = data ? offset + data.events.length : 0;
  return { totalEvents, totalThemes, pageCount, currentPage, rangeStart, rangeEnd };
}
