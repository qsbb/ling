/**
 * 记忆星图工作区（`/memory?tab=graph` 与 `/memory/graph`）。
 *
 * 数据完全来自 `/v1/memory/graph` 及其详情与重建端点：
 * - `GET /v1/memory/graph`（时间范围筛选 `from_at`/`to_at`、分页 `limit`/`offset`）
 * - `GET /v1/memory/graph/themes/{theme_id}`（展开主题，补齐当前分页之外的事件）
 * - `GET /v1/memory/graph/events/{event_id}`（事件与实时复核后的来源）
 * - `POST /v1/memory/graph/rebuild`（owner 手动重建星图，`max_sources` 1..10000）
 *
 * 展示组件 `MemoryGraphView` 与数据容器 `MemoryGraphWorkspace` 分离，
 * 使空态、purging、错误、跨页主题展开、权限与重建结果都可以独立测试。
 */
import { useCallback, useEffect, useMemo, useRef, useState } from 'react';
import { api } from '../api';
import { explainError, type ExplainedError } from '../errors';
import {
  buildMemoryGraphLayout,
  formatGraphDateRange,
  formatGraphDateTime,
  formatThemePeriod,
  graphVisibilityLabel,
  MEMORY_GRAPH_DEFAULT_LIMIT,
  MEMORY_GRAPH_DEFAULT_MAX_SOURCES,
  MEMORY_GRAPH_LIMIT_OPTIONS,
  MEMORY_GRAPH_MAX_SOURCES_MAX,
  MEMORY_GRAPH_MAX_SOURCES_MIN,
  presetTimeRange,
  validateMaxSources,
  validateTimeRange,
  type TimeRangePreset,
} from '../memoryGraph';
import { navigate } from '../route';
import type {
  MemoryGraphEvent,
  MemoryGraphEventDetail,
  MemoryGraphRebuildResponse,
  MemoryGraphResponse,
  MemoryGraphSource,
  MemoryGraphThemeDetail,
  UserInfo,
} from '../types';
import { AlertIcon, RefreshIcon } from './Icons';
import { MemoryGraphCanvas, type StarMapPlate } from './MemoryGraphCanvas';
import { MemoryGraphInspector, type DetailSectionState } from './MemoryGraphInspector';
import { OriginalDialogueModal } from './OriginalDialogueModal';
import '../memory-graph.css';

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
      detail: '该接口按登录账号授权，重试不会改变权限结果。',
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

export function rebuildErrorCopy(error: ExplainedError | null): { title: string; detail: string; retryable: boolean } {
  if (!error) return { title: '重建失败', detail: '请稍后重试。', retryable: true };
  if (error.code === 'forbidden') {
    return {
      title: '仅所有者可执行重建',
      detail: '手动重建记忆星图需要 owner 权限，当前账号无权提交。',
      retryable: false,
    };
  }
  if (error.code === 'invalid_request') {
    return {
      title: '重建参数无效',
      detail: `max_sources 必须是 ${MEMORY_GRAPH_MAX_SOURCES_MIN} 到 ${MEMORY_GRAPH_MAX_SOURCES_MAX} 之间的整数。`,
      retryable: false,
    };
  }
  return {
    title: '手动重建星图失败',
    detail: error.reason || '请稍后重试。',
    retryable: error.retriable,
  };
}

const PRESET_OPTIONS: Array<{ id: Exclude<TimeRangePreset, 'custom'>; label: string }> = [
  { id: 'all', label: '全部时间' },
  { id: '7d', label: '近 7 天' },
  { id: '30d', label: '近 30 天' },
  { id: '90d', label: '近 90 天' },
  { id: 'year', label: '今年' },
];

export interface MemoryGraphViewProps {
  graphState: GraphLoadState;
  viewMode: 'star' | 'list';
  onViewModeChange: (mode: 'star' | 'list') => void;
  plate: StarMapPlate;
  onPlateChange: (plate: StarMapPlate) => void;
  preset: TimeRangePreset;
  fromInput: string;
  toInput: string;
  rangeError: string | null;
  hasActiveRangeFilter: boolean;
  onSelectPreset: (preset: Exclude<TimeRangePreset, 'custom'>) => void;
  onFromInputChange: (value: string) => void;
  onToInputChange: (value: string) => void;
  onApplyCustomRange: () => void;
  onClearRange: () => void;
  limit: number;
  offset: number;
  onLimitChange: (limit: number) => void;
  onOffsetChange: (offset: number) => void;
  onReload: () => void;
  /** 是否显示手动重建入口（后端要求 owner 权限）。 */
  canRebuild: boolean;
  rebuildOpen: boolean;
  maxSourcesInput: string;
  maxSourcesError: string | null;
  rebuilding: boolean;
  rebuildError: ExplainedError | null;
  rebuildResult: MemoryGraphRebuildResponse | null;
  onToggleRebuild: () => void;
  onMaxSourcesChange: (value: string) => void;
  onSubmitRebuild: () => void;
  onDismissRebuildResult: () => void;
  selection: GraphSelection;
  hydratedThemes: Record<string, MemoryGraphThemeDetail>;
  themeDetail: DetailSectionState<MemoryGraphThemeDetail>;
  eventDetail: DetailSectionState<MemoryGraphEventDetail>;
  onSelectTheme: (themeId: string) => void;
  onSelectEvent: (eventId: string, fromThemeId: string | null) => void;
  onCloseInspector: () => void;
  onRetryTheme: (themeId: string) => void;
  onRetryEvent: (eventId: string) => void;
  onOpenOriginal: (source: MemoryGraphSource, sessionId: string, messageId: string) => void;
}

export function MemoryGraphView({
  graphState,
  viewMode,
  onViewModeChange,
  plate,
  onPlateChange,
  preset,
  fromInput,
  toInput,
  rangeError,
  hasActiveRangeFilter,
  onSelectPreset,
  onFromInputChange,
  onToInputChange,
  onApplyCustomRange,
  onClearRange,
  limit,
  offset,
  onLimitChange,
  onOffsetChange,
  onReload,
  canRebuild,
  rebuildOpen,
  maxSourcesInput,
  maxSourcesError,
  rebuilding,
  rebuildError,
  rebuildResult,
  onToggleRebuild,
  onMaxSourcesChange,
  onSubmitRebuild,
  onDismissRebuildResult,
  selection,
  hydratedThemes,
  themeDetail,
  eventDetail,
  onSelectTheme,
  onSelectEvent,
  onCloseInspector,
  onRetryTheme,
  onRetryEvent,
  onOpenOriginal,
}: MemoryGraphViewProps): React.ReactElement {
  const data = graphState.data;
  const isPurging = data?.state === 'purging';
  const isEmpty =
    graphState.status === 'ok' &&
    data !== null &&
    !isPurging &&
    data.events.length === 0 &&
    data.themes.length === 0;

  const pageEventIds = useMemo(
    () => new Set((data?.events ?? []).map((item) => item.id)),
    [data?.events],
  );

  const layout = useMemo(() => {
    if (!data || isPurging || (data.events.length === 0 && data.themes.length === 0)) {
      return null;
    }
    return buildMemoryGraphLayout(data, hydratedThemes);
  }, [data, hydratedThemes, isPurging]);

  /* ------------------------------------------------ 画布内时期索引条 */

  const periods = layout?.periods ?? [];
  const [activePeriodKey, setActivePeriodKey] = useState<string | null>(null);
  const [themeQuery, setThemeQuery] = useState('');
  const [focusRequest, setFocusRequest] = useState<{
    x: number;
    y: number;
    nonce: number;
    minScale?: number;
  } | null>(null);
  const focusNonce = useRef(0);

  // 主题集合变化时清掉过期的索引选中态，避免指向已不在当前页的时期
  useEffect(() => {
    if (activePeriodKey && !periods.some((p) => p.key === activePeriodKey)) {
      setActivePeriodKey(null);
    }
  }, [activePeriodKey, periods]);

  const jumpToPeriod = useCallback((entry: { key: string; x: number; y: number }) => {
    focusNonce.current += 1;
    setActivePeriodKey(entry.key);
    setFocusRequest({ x: entry.x, y: entry.y, nonce: focusNonce.current });
  }, []);

  /** 主题速查：在 34+ 主题的高密度星图里按关键词实时定位并高亮星团。 */
  const matchedThemes = useMemo(() => {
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
  }, [layout, themeQuery]);

  const highlightedThemeIds = useMemo<ReadonlySet<string> | null>(() => {
    if (!themeQuery.trim()) return null;
    return new Set(matchedThemes.map((c) => c.theme.id));
  }, [matchedThemes, themeQuery]);

  const flyToTheme = useCallback(
    (cluster: { theme: { id: string }; x: number; y: number }) => {
      focusNonce.current += 1;
      setFocusRequest({ x: cluster.x, y: cluster.y, nonce: focusNonce.current, minScale: 1.02 });
      onSelectTheme(cluster.theme.id);
    },
    [onSelectTheme],
  );

  /* ------------------------------------------------ 分页直达跳转 */

  const [pageJumpInput, setPageJumpInput] = useState('');

  const totalEvents = data?.total_events ?? 0;
  const totalThemes = data?.total_themes ?? 0;
  const pageCount = Math.max(1, Math.ceil(totalEvents / Math.max(1, limit)));
  const currentPage = Math.floor(offset / Math.max(1, limit)) + 1;
  const rangeStart = data && data.events.length > 0 ? offset + 1 : 0;
  const rangeEnd = data ? offset + data.events.length : 0;

  const goToPage = useCallback(
    (page: number) => {
      const clamped = Math.max(1, Math.min(pageCount, Math.round(page)));
      onOffsetChange((clamped - 1) * Math.max(1, limit));
      setPageJumpInput('');
    },
    [limit, onOffsetChange, pageCount],
  );

  const submitPageJump = (raw: string) => {
    const trimmed = raw.trim();
    if (!/^\d+$/.test(trimmed)) {
      setPageJumpInput('');
      return;
    }
    goToPage(Number(trimmed));
  };

  const unclusteredEvents = useMemo<MemoryGraphEvent[]>(() => {
    if (!data) return [];
    const set = new Set(data.unclustered_event_ids);
    const themed = new Set(data.themes.flatMap((t) => t.event_ids));
    return data.events.filter((ev) => set.has(ev.id) || !themed.has(ev.id));
  }, [data]);

  const summaryTheme = useMemo(() => {
    if (selection?.kind !== 'theme' || !data) return null;
    return data.themes.find((t) => t.id === selection.themeId) ?? null;
  }, [data, selection]);

  const summaryEvent = useMemo(() => {
    if (selection?.kind !== 'event') return null;
    const fromPage = data?.events.find((e) => e.id === selection.eventId);
    if (fromPage) return fromPage;
    for (const detail of Object.values(hydratedThemes)) {
      const found = detail.events.find((e) => e.id === selection.eventId);
      if (found) return found;
    }
    return null;
  }, [data, hydratedThemes, selection]);

  const errCopy = graphState.status === 'error' ? graphErrorCopy(graphState.error) : null;
  const rebuildErr = rebuildError ? rebuildErrorCopy(rebuildError) : null;

  return (
    <section className="mg-workspace" aria-label="记忆星图" data-testid="mg-workspace">
      {/* 顶部控制栏：统计摘要 + 视图切换 + 重建/刷新 */}
      <header className="mg-topbar">
        <div className="mg-topbar__title-block">
          <div className="mg-topbar__heading">
            <h2>记忆星图</h2>
            {data ? (
              <span className="mg-version-tag" title="图谱投影版本">
                {data.graph_version}
              </span>
            ) : null}
          </div>
          {data && !isPurging ? (
            <p className="mg-topbar__stats" data-testid="mg-stats" role="status">
              <span>{totalThemes} 个时期主题</span>
              <span>共 {totalEvents} 件事件</span>
              <span>当前页 {data.events.length} 件（独立 {data.unclustered_event_ids.length} 件）</span>
              {data.generated_at ? (
                <span>更新于 {formatGraphDateTime(data.generated_at)}</span>
              ) : null}
            </p>
          ) : (
            <p className="mg-topbar__stats">按后端来源关系呈现时期主题、事件节点与原对话依据。</p>
          )}
        </div>

        <div className="mg-topbar__actions">
          <div className="mg-segmented" role="group" aria-label="展示模式">
            <button
              type="button"
              aria-pressed={viewMode === 'star'}
              data-testid="mg-view-star"
              onClick={() => onViewModeChange('star')}
            >
              星图
            </button>
            <button
              type="button"
              aria-pressed={viewMode === 'list'}
              data-testid="mg-view-list"
              onClick={() => onViewModeChange('list')}
            >
              脉络清单
            </button>
          </div>

          {canRebuild ? (
            <button
              type="button"
              className="button button--small"
              data-testid="mg-rebuild-toggle"
              aria-expanded={rebuildOpen}
              disabled={rebuilding}
              onClick={onToggleRebuild}
            >
              {rebuilding ? '重建中…' : '重建星图'}
            </button>
          ) : null}

          <button
            type="button"
            className="ghost-button"
            data-testid="mg-reload"
            aria-label="刷新星图"
            disabled={graphState.status === 'loading'}
            onClick={onReload}
          >
            <RefreshIcon size={15} /> 刷新
          </button>
        </div>
      </header>

      {/* 手动重建星图面板（owner 权限） */}
      {canRebuild && rebuildOpen ? (
        <form
          className="mg-rebuild-panel"
          data-testid="mg-rebuild-panel"
          aria-label="手动重建记忆星图"
          onSubmit={(event) => {
            event.preventDefault();
            onSubmitRebuild();
          }}
        >
          <div className="mg-rebuild-panel__head">
            <strong>手动重建星图</strong>
            <span>同步按当前有效记忆与经历重算星图投影（需要 owner 权限）。</span>
          </div>

          <div className="mg-rebuild-panel__controls">
            <label className="mg-field">
              <span>最大来源数（max_sources，1–10000）</span>
              <input
                type="number"
                min={MEMORY_GRAPH_MAX_SOURCES_MIN}
                max={MEMORY_GRAPH_MAX_SOURCES_MAX}
                step={1}
                value={maxSourcesInput}
                disabled={rebuilding}
                data-testid="mg-max-sources"
                onChange={(event) => onMaxSourcesChange(event.target.value)}
              />
            </label>
            <div className="mg-rebuild-panel__presets" role="group" aria-label="常用数量">
              {[500, 2000, 10000].map((num) => (
                <button
                  key={num}
                  type="button"
                  className="mg-chip-btn"
                  disabled={rebuilding}
                  onClick={() => onMaxSourcesChange(String(num))}
                >
                  {num}
                </button>
              ))}
            </div>
            <div className="mg-rebuild-panel__submit">
              <button
                type="submit"
                className="button button--small button--primary"
                data-testid="mg-rebuild-submit"
                disabled={rebuilding || Boolean(maxSourcesError)}
              >
                {rebuilding ? '正在重建…' : '开始重建'}
              </button>
              <button
                type="button"
                className="button button--small"
                disabled={rebuilding}
                onClick={onToggleRebuild}
              >
                收起
              </button>
            </div>
          </div>

          {maxSourcesError ? (
            <p className="mg-field-error" role="alert">
              {maxSourcesError}
            </p>
          ) : null}

          {rebuildErr ? (
            <div className="mg-error-box mg-error-box--compact" role="alert" data-testid="mg-rebuild-error">
              <AlertIcon size={14} />
              <div>
                <strong>{rebuildErr.title}</strong>
                <p>{rebuildErr.detail}</p>
              </div>
              {rebuildErr.retryable ? (
                <button
                  type="button"
                  className="button button--small"
                  disabled={rebuilding}
                  onClick={onSubmitRebuild}
                >
                  重试
                </button>
              ) : null}
            </div>
          ) : null}
        </form>
      ) : null}

      {/* 重建完成结果回执 */}
      {rebuildResult ? (
        <div
          className="mg-result-banner"
          role="status"
          data-testid="mg-rebuild-result"
        >
          <div>
            <strong>星图重建完成</strong>
            <span>
              {' · '}状态 {rebuildResult.state === 'ready' ? '已就绪' : rebuildResult.state === 'empty' ? '空图谱' : rebuildResult.state}
              {' · '}{rebuildResult.themes} 个主题
              {' · '}{rebuildResult.events} 件事件
              {' · '}处理 {rebuildResult.sources} 条来源
              {rebuildResult.skipped_sources > 0 ? `（跳过 ${rebuildResult.skipped_sources} 条）` : ''}
              {' · '}构建于 {formatGraphDateTime(rebuildResult.built_at)}
            </span>
          </div>
          <button type="button" className="ghost-button" onClick={onDismissRebuildResult}>
            关闭
          </button>
        </div>
      ) : null}

      {/* 时间范围筛选栏与分页条 */}
      <div className="mg-filterbar" aria-label="时间范围与分页">
        <div className="mg-presets" role="group" aria-label="快捷时间范围">
          {PRESET_OPTIONS.map((opt) => (
            <button
              key={opt.id}
              type="button"
              className={`mg-chip-btn${preset === opt.id ? ' is-active' : ''}`}
              aria-pressed={preset === opt.id}
              data-testid={`mg-preset-${opt.id}`}
              onClick={() => onSelectPreset(opt.id)}
            >
              {opt.label}
            </button>
          ))}
        </div>

        <form
          className="mg-range-form"
          aria-label="自定义时间范围"
          onSubmit={(event) => {
            event.preventDefault();
            onApplyCustomRange();
          }}
        >
          <label className="mg-range-field">
            <span>开始</span>
            <input
              type="datetime-local"
              value={fromInput}
              aria-label="开始时间"
              data-testid="mg-from-at"
              onChange={(event) => onFromInputChange(event.target.value)}
            />
          </label>
          <span className="mg-range-sep" aria-hidden="true">至</span>
          <label className="mg-range-field">
            <span>结束</span>
            <input
              type="datetime-local"
              value={toInput}
              aria-label="结束时间"
              data-testid="mg-to-at"
              onChange={(event) => onToInputChange(event.target.value)}
            />
          </label>
          <button
            type="submit"
            className="button button--small"
            data-testid="mg-apply-range"
          >
            筛选
          </button>
          {hasActiveRangeFilter ? (
            <button
              type="button"
              className="ghost-button"
              data-testid="mg-clear-range"
              onClick={onClearRange}
            >
              清除
            </button>
          ) : null}
        </form>
      </div>

      {rangeError ? (
        <p className="mg-field-error" role="alert" data-testid="mg-range-error">
          {rangeError}
        </p>
      ) : null}

      {/* 主体状态分支 */}
      {graphState.status === 'loading' && !data ? (
        <div className="mg-state-card mg-state-card--loading" role="status" data-testid="mg-loading">
          <div className="mg-orbit-loader" aria-hidden="true">
            <span />
          </div>
          <strong>正在读取记忆星图…</strong>
          <p>正在从服务端获取时期主题与事件星体。</p>
        </div>
      ) : null}

      {graphState.status === 'error' && errCopy ? (
        <div
          className="mg-state-card mg-state-card--error"
          role="alert"
          data-testid="mg-error"
          data-error-code={graphState.error.code}
        >
          <AlertIcon size={20} />
          <div className="mg-state-card__content">
            <strong>{errCopy.title}</strong>
            <p>{errCopy.detail}</p>
            {graphState.error.traceId ? (
              <p className="mg-muted">trace：{graphState.error.traceId}</p>
            ) : null}
            <div className="mg-state-card__actions">
              {errCopy.needsPasswordChange ? (
                <a
                  href="/settings/account"
                  className="button button--small button--primary"
                  onClick={(event) => {
                    event.preventDefault();
                    navigate('/settings/account');
                  }}
                >
                  前往设置 → 账号
                </a>
              ) : null}
              {errCopy.retryable ? (
                <button
                  type="button"
                  className="button button--small"
                  data-testid="mg-retry"
                  onClick={onReload}
                >
                  <RefreshIcon size={14} /> 重试
                </button>
              ) : null}
            </div>
          </div>
        </div>
      ) : null}

      {isPurging ? (
        <div className="mg-state-card mg-state-card--purging" role="status" data-testid="mg-purging">
          <div className="mg-purge-pulse" aria-hidden="true" />
          <div className="mg-state-card__content">
            <strong>记忆正在清理中</strong>
            <p>
              当前账号存在尚未完成的记忆清理任务，清理结束前星图暂不对外呈现。
              后台任务完成后即可恢复查看，无需重复提交。
            </p>
            <div className="mg-state-card__actions">
              <button
                type="button"
                className="button button--small"
                data-testid="mg-purging-refresh"
                onClick={onReload}
              >
                <RefreshIcon size={14} /> 刷新状态
              </button>
            </div>
          </div>
        </div>
      ) : null}

      {isEmpty ? (
        <div
          className="mg-state-card mg-state-card--empty"
          data-testid={hasActiveRangeFilter ? 'mg-filtered-empty' : 'mg-empty'}
        >
          <span className="mg-empty-glyph" aria-hidden="true">✦</span>
          <div className="mg-state-card__content">
            <strong>
              {hasActiveRangeFilter ? '所选时间范围内没有记忆事件' : '当前还没有可展示的记忆星图'}
            </strong>
            <p>
              {hasActiveRangeFilter
                ? '你可以放宽开始/结束时间，或清除筛选以查看全部时期的主题与往事。'
                : '当产生有效记忆或经历并生成星图投影后，时期主题与独立往事会在这里展开。'}
            </p>
            <div className="mg-state-card__actions">
              {hasActiveRangeFilter ? (
                <button
                  type="button"
                  className="button button--small"
                  onClick={onClearRange}
                >
                  清除时间筛选
                </button>
              ) : canRebuild ? (
                <button
                  type="button"
                  className="button button--small button--primary"
                  disabled={rebuilding}
                  onClick={onToggleRebuild}
                >
                  立即重建星图
                </button>
              ) : null}
            </div>
          </div>
        </div>
      ) : null}

      {/* 主舞台（星图 / 脉络清单）+ 右侧详情检视 */}
      {data && !isPurging && !isEmpty && layout ? (
        <div
          className={`mg-body${selection ? ' mg-body--with-inspector' : ''}${
            graphState.status === 'loading' ? ' mg-body--refreshing' : ''
          }`}
        >
          <div className="mg-stage-col">
            {viewMode === 'star' && (periods.length >= 2 || layout.themes.length >= 4) ? (
              <div className="mg-nav-strip">
                {periods.length >= 2 ? (
                  <nav className="mg-period-index" aria-label="时期索引" data-testid="mg-period-index">
                    {periods.map((entry) => (
                      <button
                        key={entry.key}
                        type="button"
                        className={`mg-period-index__item${
                          activePeriodKey === entry.key ? ' is-active' : ''
                        }`}
                        aria-pressed={activePeriodKey === entry.key}
                        data-testid="mg-period-jump"
                        data-period-key={entry.key}
                        title={`定位到 ${entry.label} 的主题星域`}
                        onClick={() => jumpToPeriod(entry)}
                      >
                        {entry.label}
                        <span className="mg-period-index__count">{entry.themeCount}</span>
                      </button>
                    ))}
                  </nav>
                ) : null}

                {layout.themes.length >= 4 ? (
                  <div className="mg-theme-search" data-testid="mg-theme-search-box">
                    <input
                      type="search"
                      className="mg-theme-search__input"
                      data-testid="mg-theme-search"
                      value={themeQuery}
                      placeholder={`速查 ${layout.themes.length} 个主题…`}
                      aria-label="速查星图主题"
                      onChange={(event) => setThemeQuery(event.target.value)}
                    />
                    {themeQuery.trim() ? (
                      <span className="mg-theme-search__meta" data-testid="mg-theme-search-count">
                        命中 {matchedThemes.length}
                      </span>
                    ) : null}
                  </div>
                ) : null}
              </div>
            ) : null}

            {viewMode === 'star' && themeQuery.trim() && matchedThemes.length > 0 ? (
              <div className="mg-theme-hits" data-testid="mg-theme-hits" role="group" aria-label="匹配的主题星团">
                {matchedThemes.slice(0, 8).map((cluster) => (
                  <button
                    key={cluster.theme.id}
                    type="button"
                    className="mg-chip-btn"
                    data-testid="mg-theme-hit"
                    onClick={() => flyToTheme(cluster)}
                  >
                    {cluster.theme.summary.length > 20
                      ? `${cluster.theme.summary.slice(0, 20)}…`
                      : cluster.theme.summary}
                    <span className="mg-period-index__count">{cluster.totalEventCount}</span>
                  </button>
                ))}
              </div>
            ) : null}

            {viewMode === 'star' ? (
              <MemoryGraphCanvas
                layout={layout}
                plate={plate}
                onPlateChange={onPlateChange}
                selectedThemeId={selection?.kind === 'theme' ? selection.themeId : null}
                selectedEventId={selection?.kind === 'event' ? selection.eventId : null}
                onSelectTheme={onSelectTheme}
                onSelectEvent={onSelectEvent}
                focusRequest={focusRequest}
                highlightedThemeIds={highlightedThemeIds}
              />
            ) : (
              <div className="mg-atlas-list" data-testid="mg-atlas-list">
                {data.themes.length > 0 ? (
                  <section className="mg-atlas-section" aria-label="时期主题">
                    <header className="mg-atlas-section__head">
                      <h3>时期主题</h3>
                      <span>{data.themes.length} 组</span>
                    </header>
                    <ul className="mg-atlas-cards">
                      {data.themes.map((theme) => {
                        const isSelected =
                          selection?.kind === 'theme' && selection.themeId === theme.id;
                        const detail = hydratedThemes[theme.id];
                        const loadedCount = theme.event_ids.filter((id) => pageEventIds.has(id)).length;
                        const missingCount = Math.max(0, theme.event_ids.length - loadedCount);
                        return (
                          <li key={theme.id}>
                            <div
                              className={`mg-atlas-theme${isSelected ? ' is-selected' : ''}`}
                              data-theme-id={theme.id}
                            >
                              <button
                                type="button"
                                className="mg-atlas-theme__trigger"
                                aria-expanded={isSelected}
                                onClick={() => onSelectTheme(theme.id)}
                              >
                                <div className="mg-atlas-theme__top">
                                  <span className="mg-pill mg-pill--theme">
                                    {formatThemePeriod(theme.period_start, theme.period_end)}
                                  </span>
                                  <span className="mg-muted">
                                    {theme.event_ids.length} 件事件
                                    {missingCount > 0 && !detail
                                      ? `（${missingCount} 件在分页外，点击展开）`
                                      : ''}
                                  </span>
                                </div>
                                <p className="mg-atlas-theme__summary">{theme.summary}</p>
                                {theme.topic_terms.length > 0 ? (
                                  <div className="mg-term-list">
                                    {theme.topic_terms.map((term) => (
                                      <span key={term} className="mg-term-chip">
                                        {term}
                                      </span>
                                    ))}
                                  </div>
                                ) : null}
                              </button>
                            </div>
                          </li>
                        );
                      })}
                    </ul>
                  </section>
                ) : null}

                {unclusteredEvents.length > 0 ? (
                  <section className="mg-atlas-section" aria-label="独立事件">
                    <header className="mg-atlas-section__head">
                      <h3>独立事件</h3>
                      <span>本页 {unclusteredEvents.length} 件</span>
                    </header>
                    <ul className="mg-atlas-cards mg-atlas-cards--events">
                      {unclusteredEvents.map((ev) => {
                        const isSelected =
                          selection?.kind === 'event' && selection.eventId === ev.id;
                        return (
                          <li key={ev.id}>
                            <button
                              type="button"
                              className={`mg-atlas-event${isSelected ? ' is-selected' : ''}`}
                              data-event-id={ev.id}
                              aria-pressed={isSelected}
                              onClick={() => onSelectEvent(ev.id, null)}
                            >
                              <div className="mg-atlas-event__top">
                                <time dateTime={ev.occurred_start}>
                                  {formatGraphDateRange(ev.occurred_start, ev.occurred_end)}
                                </time>
                                <span>{graphVisibilityLabel(ev.source_visibility)}</span>
                              </div>
                              <p className="mg-atlas-event__summary">{ev.summary}</p>
                              <div className="mg-atlas-event__foot">
                                <span>{ev.source_count} 条来源</span>
                                <span>查看来源 →</span>
                              </div>
                            </button>
                          </li>
                        );
                      })}
                    </ul>
                  </section>
                ) : null}

                {data.themes.length > 0 && unclusteredEvents.length === 0 ? (
                  <p className="mg-atlas-note">当前分页的所有事件均已归属于上述时期主题。</p>
                ) : null}
              </div>
            )}

            {/* 底部分页条 */}
            <nav className="mg-pagination" aria-label="事件分页" data-testid="mg-pagination">
              <div className="mg-pagination__info">
                <span>
                  显示事件 {rangeStart}–{rangeEnd} / 共 {totalEvents} 件
                </span>
                <label className="mg-pagination__limit">
                  <span>每页</span>
                  <select
                    aria-label="每页事件数量"
                    data-testid="mg-limit-select"
                    value={limit}
                    disabled={graphState.status === 'loading'}
                    onChange={(event) => onLimitChange(Number(event.target.value))}
                  >
                    {MEMORY_GRAPH_LIMIT_OPTIONS.map((opt) => (
                      <option key={opt} value={opt}>
                        {opt} 条
                      </option>
                    ))}
                  </select>
                </label>
              </div>
              <div className="mg-pagination__buttons">
                <button
                  type="button"
                  className="button button--small"
                  data-testid="mg-first-page"
                  aria-label="跳转到第一页"
                  disabled={offset <= 0 || graphState.status === 'loading'}
                  onClick={() => onOffsetChange(0)}
                >
                  首页
                </button>
                <button
                  type="button"
                  className="button button--small"
                  data-testid="mg-prev-page"
                  disabled={offset <= 0 || graphState.status === 'loading'}
                  onClick={() => onOffsetChange(Math.max(0, offset - limit))}
                >
                  上一页
                </button>
                <span className="mg-pagination__page" data-testid="mg-page-indicator">
                  第 {currentPage} / {pageCount} 页
                </span>
                <button
                  type="button"
                  className="button button--small"
                  data-testid="mg-next-page"
                  disabled={!data.has_more || graphState.status === 'loading'}
                  onClick={() => onOffsetChange(offset + limit)}
                >
                  下一页
                </button>
                <button
                  type="button"
                  className="button button--small"
                  data-testid="mg-last-page"
                  aria-label="跳转到最后一页"
                  disabled={currentPage >= pageCount || graphState.status === 'loading'}
                  onClick={() => goToPage(pageCount)}
                >
                  末页
                </button>
                {pageCount > 1 ? (
                  <form
                    className="mg-pagination__jump"
                    onSubmit={(event) => {
                      event.preventDefault();
                      submitPageJump(pageJumpInput);
                    }}
                  >
                    <label>
                      <span className="mg-visually-hidden">跳转到页码</span>
                      <input
                        type="number"
                        min={1}
                        max={pageCount}
                        step={1}
                        value={pageJumpInput}
                        placeholder={String(currentPage)}
                        aria-label="跳转到页码"
                        data-testid="mg-page-jump-input"
                        disabled={graphState.status === 'loading'}
                        onChange={(event) => setPageJumpInput(event.target.value)}
                      />
                    </label>
                    <button
                      type="submit"
                      className="button button--small"
                      data-testid="mg-page-jump-submit"
                      disabled={graphState.status === 'loading'}
                    >
                      跳转
                    </button>
                  </form>
                ) : null}
              </div>
            </nav>
          </div>

          {selection ? (
            <MemoryGraphInspector
              selection={selection}
              summaryTheme={summaryTheme}
              summaryEvent={summaryEvent}
              pageEventIds={pageEventIds}
              themeDetail={themeDetail}
              eventDetail={eventDetail}
              onClose={onCloseInspector}
              onSelectEvent={onSelectEvent}
              onBackToTheme={onSelectTheme}
              onRetryTheme={onRetryTheme}
              onRetryEvent={onRetryEvent}
              onReloadGraph={onReload}
              onOpenOriginal={onOpenOriginal}
            />
          ) : null}
        </div>
      ) : null}
    </section>
  );
}

/* ==================================================================== 数据容器 */

export interface MemoryGraphWorkspaceProps {
  /** 登录用户信息；用于判断 owner 重建入口权限。 */
  user?: UserInfo | null;
  /** 当作为记忆页 tab 隐藏时不主动拉取；激活后拉取。 */
  active?: boolean;
}

const IDLE_THEME_DETAIL: DetailSectionState<MemoryGraphThemeDetail> = {
  status: 'idle',
  data: null,
  error: null,
};

const IDLE_EVENT_DETAIL: DetailSectionState<MemoryGraphEventDetail> = {
  status: 'idle',
  data: null,
  error: null,
};

const MEMORY_GRAPH_CACHE_TTL_MS = 60_000;
const MEMORY_GRAPH_CACHE_MAX_ENTRIES = 16;

interface MemoryGraphCacheEntry {
  data: MemoryGraphResponse;
  cachedAt: number;
}

/**
 * 模块级 SWR 缓存：按 `(from_at, to_at, limit, offset)` 索引，切换页签或返回
 * 记忆星图时立即回显最近结果并在后台静默刷新；手动刷新或重建星图时整表失效。
 */
const memoryGraphCache = new Map<string, MemoryGraphCacheEntry>();

function memoryGraphCacheKey(params: {
  from_at: string | null;
  to_at: string | null;
  limit: number;
  offset: number;
}): string {
  return JSON.stringify([params.from_at ?? '', params.to_at ?? '', params.limit, params.offset]);
}

function readFreshMemoryGraphCache(key: string): MemoryGraphResponse | null {
  const entry = memoryGraphCache.get(key);
  if (!entry) return null;
  if (Date.now() - entry.cachedAt > MEMORY_GRAPH_CACHE_TTL_MS) {
    memoryGraphCache.delete(key);
    return null;
  }
  return entry.data;
}

function writeMemoryGraphCache(key: string, data: MemoryGraphResponse): void {
  if (data.state === 'purging') {
    memoryGraphCache.delete(key);
    return;
  }
  memoryGraphCache.delete(key);
  memoryGraphCache.set(key, { data, cachedAt: Date.now() });
  while (memoryGraphCache.size > MEMORY_GRAPH_CACHE_MAX_ENTRIES) {
    const oldestKey = memoryGraphCache.keys().next().value;
    if (oldestKey === undefined) break;
    memoryGraphCache.delete(oldestKey);
  }
}

/** 供测试清理记忆星图 SWR 缓存。 */
export function clearMemoryGraphCache(): void {
  memoryGraphCache.clear();
}

export function MemoryGraphWorkspace({
  user = null,
  active = true,
}: MemoryGraphWorkspaceProps): React.ReactElement {
  const [graphState, setGraphState] = useState<GraphLoadState>(() => {
    const cached = readFreshMemoryGraphCache(
      memoryGraphCacheKey({
        from_at: null,
        to_at: null,
        limit: MEMORY_GRAPH_DEFAULT_LIMIT,
        offset: 0,
      }),
    );
    if (cached) {
      return { status: 'ok', data: cached, error: null };
    }
    return { status: 'loading', data: null, error: null };
  });
  const [viewMode, setViewMode] = useState<'star' | 'list'>('star');
  const [plate, setPlate] = useState<StarMapPlate>('sky');

  // 筛选与分页参数
  const [preset, setPreset] = useState<TimeRangePreset>('all');
  const [fromInput, setFromInput] = useState('');
  const [toInput, setToInput] = useState('');
  const [appliedFrom, setAppliedFrom] = useState<string | null>(null);
  const [appliedTo, setAppliedTo] = useState<string | null>(null);
  const [rangeError, setRangeError] = useState<string | null>(null);
  const [limit, setLimit] = useState<number>(MEMORY_GRAPH_DEFAULT_LIMIT);
  const [offset, setOffset] = useState<number>(0);
  const [reloadNonce, setReloadNonce] = useState(0);

  // 选中节点与详情状态
  const [selection, setSelection] = useState<GraphSelection>(null);
  const [hydratedThemes, setHydratedThemes] = useState<Record<string, MemoryGraphThemeDetail>>({});
  const [themeDetail, setThemeDetail] =
    useState<DetailSectionState<MemoryGraphThemeDetail>>(IDLE_THEME_DETAIL);
  const [eventDetail, setEventDetail] =
    useState<DetailSectionState<MemoryGraphEventDetail>>(IDLE_EVENT_DETAIL);

  // 手动重建状态
  const [rebuildOpen, setRebuildOpen] = useState(false);
  const [maxSourcesInput, setMaxSourcesInput] = useState(String(MEMORY_GRAPH_DEFAULT_MAX_SOURCES));
  const [rebuilding, setRebuilding] = useState(false);
  const [rebuildError, setRebuildError] = useState<ExplainedError | null>(null);
  const [rebuildResult, setRebuildResult] = useState<MemoryGraphRebuildResponse | null>(null);

  // 原对话定位弹窗
  const [originalTarget, setOriginalTarget] = useState<{
    source: MemoryGraphSource;
    sessionId: string;
    messageId: string;
  } | null>(null);

  const graphReqSeq = useRef(0);
  const themeReqSeq = useRef(0);
  const eventReqSeq = useRef(0);
  const themeAbortRef = useRef<AbortController | null>(null);
  const eventAbortRef = useRef<AbortController | null>(null);

  const canRebuild = !user || user.role === 'owner';
  const maxSourcesValidation = validateMaxSources(maxSourcesInput);
  const maxSourcesError = maxSourcesValidation.ok ? null : maxSourcesValidation.message;

  // 加载星图主数据（命中 SWR 缓存时先回显旧快照，同时后台静默刷新）
  useEffect(() => {
    if (!active) return undefined;
    const seq = ++graphReqSeq.current;
    const controller = new AbortController();
    const cacheKey = memoryGraphCacheKey({
      from_at: appliedFrom,
      to_at: appliedTo,
      limit,
      offset,
    });
    const cached = readFreshMemoryGraphCache(cacheKey);
    if (cached) {
      setGraphState({ status: 'loading', data: cached, error: null });
    } else {
      setGraphState((prev) => ({ status: 'loading', data: prev.data, error: null }));
    }

    api
      .memoryGraph(
        {
          from_at: appliedFrom,
          to_at: appliedTo,
          limit,
          offset,
        },
        controller.signal,
      )
      .then((response) => {
        if (seq !== graphReqSeq.current) return;
        writeMemoryGraphCache(cacheKey, response);
        setGraphState({ status: 'ok', data: response, error: null });
      })
      .catch((cause) => {
        if (cause instanceof DOMException && cause.name === 'AbortError') return;
        if (seq !== graphReqSeq.current) return;
        setGraphState({ status: 'error', data: null, error: explainError(cause) });
      });

    return () => {
      controller.abort();
    };
  }, [active, appliedFrom, appliedTo, limit, offset, reloadNonce]);

  useEffect(
    () => () => {
      themeAbortRef.current?.abort();
      eventAbortRef.current?.abort();
    },
    [],
  );

  const fetchThemeDetail = useCallback((themeId: string) => {
    themeAbortRef.current?.abort();
    const controller = new AbortController();
    themeAbortRef.current = controller;
    const seq = ++themeReqSeq.current;
    setThemeDetail({ status: 'loading', data: null, error: null });

    api
      .memoryGraphTheme(themeId, controller.signal)
      .then((detail) => {
        if (seq !== themeReqSeq.current) return;
        setThemeDetail({ status: 'ok', data: detail, error: null });
        setHydratedThemes((prev) => ({ ...prev, [detail.id]: detail }));
      })
      .catch((cause) => {
        if (cause instanceof DOMException && cause.name === 'AbortError') return;
        if (seq !== themeReqSeq.current) return;
        setThemeDetail({ status: 'error', data: null, error: explainError(cause) });
      });
  }, []);

  const fetchEventDetail = useCallback((eventId: string) => {
    eventAbortRef.current?.abort();
    const controller = new AbortController();
    eventAbortRef.current = controller;
    const seq = ++eventReqSeq.current;
    setEventDetail({ status: 'loading', data: null, error: null });

    api
      .memoryGraphEvent(eventId, controller.signal)
      .then((detail) => {
        if (seq !== eventReqSeq.current) return;
        setEventDetail({ status: 'ok', data: detail, error: null });
      })
      .catch((cause) => {
        if (cause instanceof DOMException && cause.name === 'AbortError') return;
        if (seq !== eventReqSeq.current) return;
        setEventDetail({ status: 'error', data: null, error: explainError(cause) });
      });
  }, []);

  const handleSelectTheme = useCallback(
    (themeId: string) => {
      setSelection({ kind: 'theme', themeId });
      fetchThemeDetail(themeId);
    },
    [fetchThemeDetail],
  );

  const handleSelectEvent = useCallback(
    (eventId: string, fromThemeId: string | null) => {
      setSelection({ kind: 'event', eventId, fromThemeId });
      fetchEventDetail(eventId);
    },
    [fetchEventDetail],
  );

  const handleCloseInspector = useCallback(() => {
    themeAbortRef.current?.abort();
    eventAbortRef.current?.abort();
    setSelection(null);
    setThemeDetail(IDLE_THEME_DETAIL);
    setEventDetail(IDLE_EVENT_DETAIL);
  }, []);

  const handleReload = useCallback(() => {
    memoryGraphCache.clear();
    setHydratedThemes({});
    setReloadNonce((n) => n + 1);
    if (selection?.kind === 'theme') {
      fetchThemeDetail(selection.themeId);
    } else if (selection?.kind === 'event') {
      fetchEventDetail(selection.eventId);
    }
  }, [fetchEventDetail, fetchThemeDetail, selection]);

  const handleSelectPreset = useCallback((next: Exclude<TimeRangePreset, 'custom'>) => {
    setPreset(next);
    setRangeError(null);
    const { fromLocal, toLocal } = presetTimeRange(next);
    setFromInput(fromLocal);
    setToInput(toLocal);
    const validated = validateTimeRange(fromLocal, toLocal);
    if (validated.ok) {
      setAppliedFrom(validated.fromAt);
      setAppliedTo(validated.toAt);
      setOffset(0);
      setHydratedThemes({});
      setSelection(null);
    }
  }, []);

  const handleApplyCustomRange = useCallback(() => {
    const validated = validateTimeRange(fromInput, toInput);
    if (!validated.ok) {
      setRangeError(validated.message);
      return;
    }
    setRangeError(null);
    setPreset(validated.fromAt || validated.toAt ? 'custom' : 'all');
    setAppliedFrom(validated.fromAt);
    setAppliedTo(validated.toAt);
    setOffset(0);
    setHydratedThemes({});
    setSelection(null);
  }, [fromInput, toInput]);

  const handleClearRange = useCallback(() => {
    setPreset('all');
    setFromInput('');
    setToInput('');
    setRangeError(null);
    setAppliedFrom(null);
    setAppliedTo(null);
    setOffset(0);
    setHydratedThemes({});
    setSelection(null);
  }, []);

  const handleLimitChange = useCallback((nextLimit: number) => {
    setLimit(nextLimit);
    setOffset(0);
    setHydratedThemes({});
  }, []);

  const handleSubmitRebuild = useCallback(async () => {
    const validated = validateMaxSources(maxSourcesInput);
    if (!validated.ok || rebuilding) return;
    setRebuilding(true);
    setRebuildError(null);
    try {
      const result = await api.rebuildMemoryGraph({ max_sources: validated.value });
      memoryGraphCache.clear();
      setRebuildResult(result);
      setRebuildOpen(false);
      setOffset(0);
      setHydratedThemes({});
      setSelection(null);
      setThemeDetail(IDLE_THEME_DETAIL);
      setEventDetail(IDLE_EVENT_DETAIL);
      setReloadNonce((n) => n + 1);
    } catch (cause) {
      setRebuildError(explainError(cause));
    } finally {
      setRebuilding(false);
    }
  }, [maxSourcesInput, rebuilding]);

  return (
    <>
      <MemoryGraphView
        graphState={graphState}
        viewMode={viewMode}
        onViewModeChange={setViewMode}
        plate={plate}
        onPlateChange={setPlate}
        preset={preset}
        fromInput={fromInput}
        toInput={toInput}
        rangeError={rangeError}
        hasActiveRangeFilter={Boolean(appliedFrom || appliedTo)}
        onSelectPreset={handleSelectPreset}
        onFromInputChange={(value) => {
          setFromInput(value);
          setPreset('custom');
          setRangeError(null);
        }}
        onToInputChange={(value) => {
          setToInput(value);
          setPreset('custom');
          setRangeError(null);
        }}
        onApplyCustomRange={handleApplyCustomRange}
        onClearRange={handleClearRange}
        limit={limit}
        offset={offset}
        onLimitChange={handleLimitChange}
        onOffsetChange={setOffset}
        onReload={handleReload}
        canRebuild={canRebuild}
        rebuildOpen={rebuildOpen}
        maxSourcesInput={maxSourcesInput}
        maxSourcesError={maxSourcesError}
        rebuilding={rebuilding}
        rebuildError={rebuildError}
        rebuildResult={rebuildResult}
        onToggleRebuild={() => {
          setRebuildError(null);
          setRebuildOpen((open) => !open);
        }}
        onMaxSourcesChange={setMaxSourcesInput}
        onSubmitRebuild={() => void handleSubmitRebuild()}
        onDismissRebuildResult={() => setRebuildResult(null)}
        selection={selection}
        hydratedThemes={hydratedThemes}
        themeDetail={themeDetail}
        eventDetail={eventDetail}
        onSelectTheme={handleSelectTheme}
        onSelectEvent={handleSelectEvent}
        onCloseInspector={handleCloseInspector}
        onRetryTheme={fetchThemeDetail}
        onRetryEvent={fetchEventDetail}
        onOpenOriginal={(source, sessionId, messageId) =>
          setOriginalTarget({ source, sessionId, messageId })
        }
      />

      {originalTarget ? (
        <OriginalDialogueModal
          source={originalTarget.source}
          sessionId={originalTarget.sessionId}
          messageId={originalTarget.messageId}
          onClose={() => setOriginalTarget(null)}
        />
      ) : null}
    </>
  );
}
