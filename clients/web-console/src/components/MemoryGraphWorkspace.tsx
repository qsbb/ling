import { createPortal } from 'react-dom';
import { MemoryGalaxy } from './memory/galaxy/MemoryGalaxy';
import type { Lens } from './memory/galaxy/atlasData';
import { useCallback, useEffect, useLayoutEffect, useMemo, useRef, useState } from 'react';
import { api, ApiError } from '../api';
import { GistControls } from './memory/GistEditor';
import { explainError, type ExplainedError } from '../errors';
import {
  buildMemoryGraphLayout,
  formatGraphDateRange,
  formatGraphDateTime,
  formatThemePeriod,
  graphVisibilityLabel,
  graphThemeCaption,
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
  MemoryGraphRebuildResponse,
  MemoryGraphSource,
  MemoryGraphThemeDetail,
  UserInfo,
} from '../types';
import { AlertIcon, RefreshIcon } from './Icons';
import { MemoryGraphCanvas, type GraphViewport, type StarMapPlate } from './MemoryGraphCanvas';
import { MemoryGraphInspector, type DetailSectionState } from './MemoryGraphInspector';
import { OriginalDialogueModal } from './OriginalDialogueModal';
import {
  collectUnclusteredEvents,
  computeGraphPagination,
  filterMatchedThemes,
  findSummaryEvent,
  findSummaryTheme,
  graphErrorCopy,
  IDLE_EVENT_DETAIL,
  IDLE_THEME_DETAIL,
  PRESET_OPTIONS,
  rebuildErrorCopy,
  sameGraphEvent,
  sameGraphTheme,
  type GraphErrorCopy,
  type GraphLoadState,
  type GraphSelection,
} from './memory/graphUtils';
import { accessLost, useGraphPage, type ThemePhase } from './memory/useGraphPage';
import '../memory-graph.css';

export {
  graphErrorCopy,
  rebuildErrorCopy,
  sameGraphEvent,
  sameGraphTheme,
  type GraphErrorCopy,
  type GraphLoadState,
  type GraphSelection,
};

export interface MemoryGraphViewProps {
  active?: boolean;
  graphState: GraphLoadState;
  switcher?: React.ReactNode;
  onFindRecord?: (memoryId: string) => void;
  onSearchAll?: () => void;
  themePhase?: ThemePhase;
  onRetryThemes?: () => void;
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

type MemoryGraphEventDetail = import('../types').MemoryGraphEventDetail;

export function MemoryGraphView({
  active = true,
  graphState,
  switcher,
  onFindRecord,
  onSearchAll,
  themePhase = 'ready',
  onRetryThemes,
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
  const [customRange, setCustomRange] = useState(false);
  const data = graphState.data;
  const themesPending = themePhase !== 'ready';
  const isPurging = data?.state === 'purging';
  const isEmpty =
    graphState.status === 'ok' &&
    data !== null &&
    !isPurging &&
    data.total_events === 0 && data.events.length === 0 && data.themes.length === 0;

  const pageEventIds = useMemo(
    () => new Set((data?.events ?? []).map((item) => item.id)),
    [data?.events],
  );

  const layout = useMemo(() => {
    if (!data || data.points || isPurging || isEmpty) {
      return null;
    }
    return buildMemoryGraphLayout(data, hydratedThemes);
  }, [data, hydratedThemes, isPurging, isEmpty]);

  const periods = layout?.periods ?? [];
  const [activePeriodKey, setActivePeriodKey] = useState<string | null>(null);
  const [themeQuery, setThemeQuery] = useState('');
  const [lens, setLens] = useState<Lens>('story');
  const [focusRequest, setFocusRequest] = useState<{
    x: number;
    y: number;
    nonce: number;
    minScale?: number;
  } | null>(null);
  const focusNonce = useRef(0);
  const workspace = useRef<HTMLElement>(null);
  const viewport = useRef<GraphViewport | null>(null);
  const returning = useRef<GraphSelection>(null);
  const waitingForTheme = useRef(false);

  // Keep only identifiers. Never use stale text to restore a record, even if
  // the user merely switched tabs. A cross-page event must be a current
  // member of its freshly fetched theme before asking for any source.
  useLayoutEffect(() => {
    if (!data || viewMode !== 'star') setFocusRequest(null);
    if (!active) {
      if (selection) returning.current = selection;
      waitingForTheme.current = false;
      return;
    }
    if (graphState.status === 'loading') return;
    if (data?.points && returning.current && !selection) {
      const target = returning.current;
      returning.current = null;
      if (target.kind === 'theme' && data.themes.some(item => item.id === target.themeId)) {
        onSelectTheme(target.themeId);
      } else if (target.kind === 'event' && data.points.some(([id]) => id === target.eventId)) {
        const parent = data.themes.find(item => item.id === target.fromThemeId && item.event_ids.includes(target.eventId));
        onSelectEvent(target.eventId, parent?.id ?? null);
      }
      return;
    }
    if (!layout || !data) {
      returning.current = null;
      viewport.current = null;
      return;
    }
    const target = returning.current;
    if (!target) return;
    if (selection) {
      returning.current = null;
      const selector = selection.kind === 'event'
        ? 'button[data-event-id][aria-pressed="true"]'
        : 'button[data-theme-id][aria-pressed="true"], .mg-atlas-theme__trigger[aria-expanded="true"]';
      const button = workspace.current?.querySelector<HTMLButtonElement>(selector)
        ?? workspace.current?.querySelector<HTMLButtonElement>('.mg-inspector__back');
      button?.focus({ preventScroll: true });
      return;
    }
    if (target.kind === 'event' && pageEventIds.has(target.eventId)) {
      onSelectEvent(target.eventId, layout.eventMap[target.eventId]?.themeId ?? null);
      return;
    }
    if (themePhase === 'loading') return;
    if (target.kind === 'theme') {
      if (layout.themeMap[target.themeId]) onSelectTheme(target.themeId);
      else returning.current = null;
      return;
    }
    const parent = data.themes.find(item => item.event_ids.includes(target.eventId));
    if (!parent || themeDetail.status === 'error') {
      returning.current = null;
    } else if (hydratedThemes[parent.id]?.events.some(item => item.id === target.eventId)) {
      onSelectEvent(target.eventId, parent.id);
    } else if (!waitingForTheme.current) {
      waitingForTheme.current = true;
      onRetryTheme(parent.id);
    }
  }, [active, data, graphState.status, layout, pageEventIds, selection, onSelectEvent, onSelectTheme,
    themePhase, themeDetail.status, hydratedThemes, onRetryTheme, viewMode]);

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

  const matchedThemes = useMemo(
    () => filterMatchedThemes(layout, themeQuery),
    [layout, themeQuery],
  );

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

  const [pageJumpInput, setPageJumpInput] = useState('');
  const { totalEvents, totalThemes, pageCount, currentPage, rangeStart, rangeEnd } =
    computeGraphPagination(data, limit, offset);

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

  const unclusteredEvents = useMemo(() => collectUnclusteredEvents(data), [data]);
  const summaryTheme = useMemo(() => findSummaryTheme(data, selection), [data, selection]);
  const summaryEvent = useMemo(
    () => findSummaryEvent(data, hydratedThemes, selection),
    [data, hydratedThemes, selection],
  );

  const inspector = {
    selection, summaryTheme, summaryEvent, pageEventIds, themeDetail, eventDetail, onClose: onCloseInspector,
    onSelectEvent, onBackToTheme: onSelectTheme, onRetryTheme, onRetryEvent, onReloadGraph: onReload,
    onFindRecord, onOpenOriginal,
  };

  const errCopy = graphState.status === 'error' ? graphErrorCopy(graphState.error) : null;
  const rebuildErr = rebuildError ? rebuildErrorCopy(rebuildError) : null;

  return (
    <section ref={workspace} className={data?.points ? 'mg-workspace mg-atlas-space' : 'mg-workspace'} aria-label="记忆星图" data-testid="mg-workspace"
      onPointerDownCapture={() => { returning.current = null; }}
      onKeyDownCapture={() => { returning.current = null; }}>
      <header className="mg-tools">
        {switcher}
        <div className="mg-tools__controls">
          <form
            className="mg-library-search"
            data-testid="mg-theme-search-box"
            role="search"
            onSubmit={event => {
              event.preventDefault();
              const term = themeQuery.trim();
              if (!term) return;
              onSearchAll?.();
              navigate(`/memory?tab=content&q=${encodeURIComponent(term)}`);
            }}
          >
            <svg width="16" height="16" viewBox="0 0 24 24" fill="none" stroke="currentColor"
              strokeWidth="1.8" strokeLinecap="round" aria-hidden="true">
              <circle cx="10" cy="10" r="7" /><path d="m15 15 6 6" />
            </svg>
            <input
              type="search" data-testid="mg-theme-search" value={themeQuery}
              placeholder="找主题或搜索记忆" maxLength={200} aria-label="找主题或搜索记忆"
              onChange={event => {
                if (data?.points && selection) onCloseInspector();
                setThemeQuery(event.target.value);
              }}
            />
            {themeQuery.trim() && <button type="submit" className="mg-text-link">搜全部记忆</button>}
          </form>
          <select
            className="mg-date-select"
            aria-label="时间范围"
            value={customRange ? 'custom' : preset}
            onChange={event => {
              const next = event.target.value as TimeRangePreset;
              setCustomRange(next === 'custom');
              if (next !== 'custom') onSelectPreset(next);
            }}
          >
            {PRESET_OPTIONS.map(opt => <option key={opt.id} value={opt.id}>{opt.label}</option>)}
            <option value="custom">自定义时间</option>
          </select>
          <button
            type="button" className="button button--small mg-read-mode"
            data-testid={viewMode === 'star' ? 'mg-view-list' : 'mg-view-star'}
            onClick={() => onViewModeChange(viewMode === 'star' ? 'list' : 'star')}
          >
            {viewMode === 'star' ? '脉络清单' : '返回星图'}
          </button>
          <button
            type="button" className="icon-button mg-refresh" data-testid="mg-reload"
            aria-label="刷新星图" title="刷新星图"
            disabled={graphState.status === 'loading'} onClick={onReload}
          >
            <RefreshIcon size={16} />
          </button>
          {canRebuild && (
            <details className="mg-more" onBlur={e => {
              if (!e.currentTarget.contains(e.relatedTarget)) e.currentTarget.open = false;
            }} onKeyDown={e => {
              if (e.key === 'Escape') e.currentTarget.open = false;
            }}>
              <summary aria-label="更多星图操作" title="更多星图操作">•••</summary>
              <button
                type="button" className="button" data-testid="mg-rebuild-toggle"
                aria-expanded={rebuildOpen} disabled={rebuilding}
                onClick={event => {
                  event.currentTarget.closest('details')?.removeAttribute('open');
                  onToggleRebuild();
                }}
              >
                {rebuilding ? '重建中…' : rebuildOpen ? '收起重建' : '重建星图'}
              </button>
            </details>
          )}
        </div>
        {(customRange || preset === 'custom') && (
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
            <span className="mg-range-sep" aria-hidden="true">
              至
            </span>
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
            <button type="submit" className="button button--small" data-testid="mg-apply-range">
              筛选
            </button>
            {hasActiveRangeFilter ? (
              <button
                type="button"
                className="ghost-button"
                data-testid="mg-clear-range"
                onClick={() => { setCustomRange(false); onClearRange(); }}
              >
                清除
              </button>
            ) : null}
          </form>
        )}
      </header>

      {data && !data.points && !isPurging && (
        <div className="mg-summary" role="status" data-testid="mg-stats">
          <span>共 {totalEvents} 件事件</span>
          {themePhase === 'loading' && <span data-testid="mg-themes-loading">正在加载主题…</span>}
          {!themesPending && <span>{totalThemes} 个时期主题</span>}
          {!themesPending && themeQuery.trim() && (
            <span data-testid="mg-theme-search-count">匹配 {matchedThemes.length} 个主题</span>
          )}
          {data.generated_at && <time dateTime={data.generated_at}>更新于 {formatGraphDateTime(data.generated_at)}</time>}
        </div>
      )}

      {themePhase === 'failed' && (
        <div role="status" className="mg-partial" data-testid="mg-themes-failed">
          暂时无法加载主题，仍可查看已读取的事件。
          <button type="button" className="ghost-button" onClick={onRetryThemes}>重试主题</button>
        </div>
      )}

      {data?.graph_version === 'gist-v1' && !isPurging && data.gist_mode !== 'records' && (
        data.gist_processing === false
          ? <div role="status" className="mg-partial">整理已暂停。可在学习设置中恢复。</div>
          : <GistControls
              pending={data.pending ?? 0} retryable={data.retryable}
              oldestSeconds={data.oldest_pending_seconds} onReload={onReload}
            />
      )}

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
            <span>按当前有效记忆与经历重新整理星图（仅所有者可用）。</span>
          </div>

          <div className="mg-rebuild-panel__controls">
            <label className="mg-field">
              <span>最多纳入记忆条数（1–10000）</span>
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
              <button type="button" className="button button--small" disabled={rebuilding} onClick={onToggleRebuild}>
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

      {rebuildResult ? (
        <div className="mg-result-banner" role="status" data-testid="mg-rebuild-result">
          <div>
            <strong>星图重建完成</strong>
            <span>
              {' · '}状态{' '}
              {rebuildResult.state === 'ready'
                ? '已就绪'
                : rebuildResult.state === 'empty'
                  ? '空图谱'
                  : rebuildResult.state}
              {' · '}
              {rebuildResult.themes} 个主题
              {' · '}
              {rebuildResult.events} 件事件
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

      {rangeError ? (
        <p className="mg-field-error" role="alert" data-testid="mg-range-error">
          {rangeError}
        </p>
      ) : null}

      {graphState.status === 'loading' && !data ? (
        <div className="mg-state-card mg-state-card--loading" role="status" data-testid="mg-loading">
          <div className="mg-orbit-loader" aria-hidden="true">
            <span />
          </div>
          <strong>正在读取记忆星图…</strong>
          <p>正在读取可见事件。</p>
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
            {graphState.error.traceId ? <p className="mg-muted">trace：{graphState.error.traceId}</p> : null}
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
                <button type="button" className="button button--small" data-testid="mg-retry" onClick={onReload}>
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
          <span className="mg-empty-glyph" aria-hidden="true">
            ✦
          </span>
          <div className="mg-state-card__content">
            <strong>{hasActiveRangeFilter ? '所选时间范围内没有记忆事件' : '当前还没有可展示的记忆星图'}</strong>
            <p>
              {hasActiveRangeFilter
                ? '你可以放宽开始/结束时间，或清除筛选以查看全部时期的主题与往事。'
                : data?.gist_mode === 'records'
                  ? '当前仅按需查阅记录。可在学习设置中恢复展示经历。'
                  : data?.graph_version === 'gist-v1'
                    ? data.gist_processing === false ? '还没有已整理的经历。' : '值得记住的经历会出现在这里。你也可以选择整理旧记录。'
                  : '当产生有效记忆或经历并生成星图后，时期主题与独立往事会在这里展开。'}
            </p>
            <div className="mg-state-card__actions">
              {hasActiveRangeFilter ? (
                <button type="button" className="button button--small" onClick={() => { setCustomRange(false); onClearRange(); }}>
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

      {data?.points && !isPurging && !isEmpty ? (
        <MemoryGalaxy
          lens={lens}
          onLensChange={setLens}
          points={data.points}
          themes={data.themes}
          query={themeQuery}
          clearQuery={() => setThemeQuery('')}
          list={viewMode === 'list'}
          plate={plate}
          onPlateChange={onPlateChange}
          inspector={inspector}
        />
      ) : data && !isPurging && !isEmpty && layout ? (
        <div
          className={`mg-body${selection ? ' mg-body--with-inspector' : ''}${
            graphState.status === 'loading' ? ' mg-body--refreshing' : ''
          }`}
        >
          <div className="mg-stage-col">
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
                    {graphThemeCaption(cluster.theme).slice(0, 20)}
                    <span className="mg-period-index__count">{cluster.totalEventCount}</span>
                  </button>
                ))}
              </div>
            ) : null}

            {viewMode === 'star' ? (
              <MemoryGraphCanvas
                viewport={viewport}
                layout={layout}
                themesPending={themesPending}
                onClearSelection={onCloseInspector}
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
                        const isSelected = selection?.kind === 'theme' && selection.themeId === theme.id;
                        const detail = hydratedThemes[theme.id];
                        const loadedCount = theme.event_ids.filter((id) => pageEventIds.has(id)).length;
                        const missingCount = Math.max(0, theme.event_ids.length - loadedCount);
                        return (
                          <li key={theme.id}>
                            <div className={`mg-atlas-theme${isSelected ? ' is-selected' : ''}`} data-theme-id={theme.id}>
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
                                    {missingCount > 0 && !detail ? `（${missingCount} 件在分页外，点击展开）` : ''}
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
                  <section className="mg-atlas-section" aria-label={themesPending ? '当前事件' : '独立事件'}>
                    <header className="mg-atlas-section__head">
                      <h3>{themesPending ? '当前事件' : '独立事件'}</h3>
                      <span>本页 {unclusteredEvents.length} 件</span>
                    </header>
                    <ul className="mg-atlas-cards mg-atlas-cards--events">
                      {unclusteredEvents.map((ev) => {
                        const isSelected = selection?.kind === 'event' && selection.eventId === ev.id;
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

            {/* 主题补齐时，时期按钮不能出现在用户刚要点击的星点位置。 */}
            {viewMode === 'star' && periods.length >= 2 ? (
              <div className="mg-nav-strip">
                <nav className="mg-period-index" aria-label="时期索引" data-testid="mg-period-index">
                  {periods.map((entry) => (
                    <button
                      key={entry.key}
                      type="button"
                      className={`mg-period-index__item${activePeriodKey === entry.key ? ' is-active' : ''}`}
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
              </div>
            ) : null}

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
              {...inspector}
              key={selection.kind === 'theme' ? 't:' + selection.themeId : 'e:' + selection.eventId}
              selection={selection.kind === 'event' && !selection.fromThemeId
                ? { ...selection, fromThemeId: layout?.eventMap[selection.eventId]?.themeId ?? null }
                : selection}
            />
          ) : null}
        </div>
      ) : null}
    </section>
  );
}

export interface MemoryGraphWorkspaceProps {
  switcher?: React.ReactNode;
  onFindRecord?: (memoryId: string) => void;
  onSearchAll?: () => void;
  user?: UserInfo | null;
  active?: boolean;
}

export function MemoryGraphWorkspace({
  switcher,
  onFindRecord,
  onSearchAll,
  user = null,
  active = true,
}: MemoryGraphWorkspaceProps): React.ReactElement {
  const [viewMode, setViewMode] = useState<'star' | 'list'>('star');
  const [plate, setPlate] = useState<StarMapPlate>('sky');

  const [preset, setPreset] = useState<TimeRangePreset>('all');
  const [fromInput, setFromInput] = useState('');
  const [toInput, setToInput] = useState('');
  const [appliedFrom, setAppliedFrom] = useState<string | null>(null);
  const [appliedTo, setAppliedTo] = useState<string | null>(null);
  const [rangeError, setRangeError] = useState<string | null>(null);
  const [limit, setLimit] = useState<number>(MEMORY_GRAPH_DEFAULT_LIMIT);
  const [offset, setOffset] = useState<number>(0);
  const [reloadNonce, setReloadNonce] = useState(0);

  const [selection, setSelection] = useState<GraphSelection>(null);
  const [hydratedThemes, setHydratedThemes] = useState<Record<string, MemoryGraphThemeDetail>>({});
  const [themeDetail, setThemeDetail] =
    useState<DetailSectionState<MemoryGraphThemeDetail>>(IDLE_THEME_DETAIL);
  const [eventDetail, setEventDetail] =
    useState<DetailSectionState<MemoryGraphEventDetail>>(IDLE_EVENT_DETAIL);

  const [rebuildOpen, setRebuildOpen] = useState(false);
  const [maxSourcesInput, setMaxSourcesInput] = useState(String(MEMORY_GRAPH_DEFAULT_MAX_SOURCES));
  const [rebuilding, setRebuilding] = useState(false);
  const [rebuildError, setRebuildError] = useState<ExplainedError | null>(null);
  const [rebuildResult, setRebuildResult] = useState<MemoryGraphRebuildResponse | null>(null);

  const [originalTarget, setOriginalTarget] = useState<{
    source: MemoryGraphSource;
    sessionId: string;
    messageId: string;
  } | null>(null);

  const restartGraph = useCallback(() => setOffset(0), []);
  const { graph: graphState, phase, retryThemes, invalidate } = useGraphPage(
    active, { from_at: appliedFrom, to_at: appliedTo, limit, offset }, reloadNonce, restartGraph,
  );
  const themeReqSeq = useRef(0);
  const eventReqSeq = useRef(0);
  const themeAbortRef = useRef<AbortController | null>(null);
  const eventAbortRef = useRef<AbortController | null>(null);

  const canRebuild = user?.role === 'owner' && graphState.data?.graph_version !== 'gist-v1';
  const maxSourcesValidation = validateMaxSources(maxSourcesInput);
  const maxSourcesError = maxSourcesValidation.ok ? null : maxSourcesValidation.message;

  const clearDetails = useCallback(() => {
    ++themeReqSeq.current;
    ++eventReqSeq.current;
    themeAbortRef.current?.abort();
    eventAbortRef.current?.abort();
    setOriginalTarget(null);
    setThemeDetail(IDLE_THEME_DETAIL);
    setEventDetail(IDLE_EVENT_DETAIL);
    setSelection(null);
  }, []);

  useEffect(() => {
    if (!graphState.data || graphState.data.state === 'purging') {
      clearDetails();
      setHydratedThemes({});
    }
  }, [graphState.data?.events, clearDetails]);

  // An event may have been opened while the second, range-wide read
  // was in flight. Cancel its detail if that read no longer authorizes it.
  useLayoutEffect(() => {
    const points = graphState.data?.points;
    if (!points || selection?.kind !== 'event') return;
    const point = points.find(([id]) => id === selection.eventId);
    const event = eventDetail.data;
    if (!point || (event && (event.occurred_start !== point[1] || event.summary !== point[2]))) clearDetails();
  }, [graphState.data?.points, selection, eventDetail.data, clearDetails]);

  // New page nodes can request fresh detail during layout. Cleanup tied to
  // the previous page's events would cancel that new request after paint.
  useEffect(() => () => {
    themeAbortRef.current?.abort();
    eventAbortRef.current?.abort();
  }, []);

  const refreshChangedPage = useCallback(() => {
    clearDetails();
    setHydratedThemes({});
    setReloadNonce(n => n + 1);
  }, [clearDetails]);

  const handleDetailAccessLoss = useCallback((cause: unknown) => {
    // A withdrawn original may remove just one item. Read a fresh first page
    // without the old snapshot or selection. Page errors stay with useGraphPage.
    if (cause instanceof ApiError && cause.status === 404 && cause.code === 'not_found') {
      setOffset(0);
      refreshChangedPage();
      return;
    }
    invalidate(cause);
  }, [invalidate, refreshChangedPage]);

  const fetchThemeDetail = useCallback((themeId: string) => {
    themeAbortRef.current?.abort();
    const controller = new AbortController();
    themeAbortRef.current = controller;
    const seq = ++themeReqSeq.current;
    setThemeDetail({ status: 'loading', data: null, error: null });

    api
      .memoryGraphTheme(themeId, controller.signal, {
        from_at: appliedFrom, to_at: appliedTo,
        ...(graphState.data?.points ? { include_sources: false } : {}),
      })
      .then((detail) => {
        if (controller.signal.aborted || seq !== themeReqSeq.current) return;
        const data = graphState.data;
        const summary = data?.themes.find(theme => theme.id === themeId);
        const points = data?.points && new Map(data.points.map(item => [item[0], item]));
        const changed = points && detail.events.some(event => {
          const point = points.get(event.id);
          return !point || point[1] !== event.occurred_start || point[2] !== event.summary;
        });
        if (!data || !summary || changed || !sameGraphTheme(summary, detail, data.events)) {
          refreshChangedPage();
          return;
        }
        setThemeDetail({ status: 'ok', data: detail, error: null });
        if (!data.points) setHydratedThemes((prev) => ({ ...prev, [detail.id]: detail }));
      })
      .catch((cause) => {
        if (cause instanceof DOMException && cause.name === 'AbortError') return;
        if (controller.signal.aborted || seq !== themeReqSeq.current) return;
        if (accessLost(cause)) return handleDetailAccessLoss(cause);
        setThemeDetail({ status: 'error', data: null, error: explainError(cause) });
      });
  }, [handleDetailAccessLoss, appliedFrom, appliedTo, graphState.data, refreshChangedPage]);

  const fetchEventDetail = useCallback((eventId: string) => {
    eventAbortRef.current?.abort();
    const controller = new AbortController();
    eventAbortRef.current = controller;
    const seq = ++eventReqSeq.current;
    setEventDetail({ status: 'loading', data: null, error: null });

    api
      .memoryGraphEvent(eventId, controller.signal)
      .then((detail) => {
        if (controller.signal.aborted || seq !== eventReqSeq.current) return;
        const summary = findSummaryEvent(graphState.data, hydratedThemes, {
          kind: 'event', eventId, fromThemeId: null,
        });
        const point = graphState.data?.points?.find(([id]) => id === eventId);
        const unchanged = summary ? sameGraphEvent(summary, detail)
          : point && point[0] === detail.id && point[1] === detail.occurred_start && point[2] === detail.summary;
        if (!unchanged) {
          refreshChangedPage();
          return;
        }
        setEventDetail({ status: 'ok', data: detail, error: null });
      })
      .catch((cause) => {
        if (cause instanceof DOMException && cause.name === 'AbortError') return;
        if (controller.signal.aborted || seq !== eventReqSeq.current) return;
        if (accessLost(cause)) return handleDetailAccessLoss(cause);
        setEventDetail({ status: 'error', data: null, error: explainError(cause) });
      });
  }, [handleDetailAccessLoss, graphState.data, hydratedThemes, refreshChangedPage]);

  const handleSelectTheme = useCallback(
    (themeId: string) => {
      eventAbortRef.current?.abort();
      setSelection({ kind: 'theme', themeId });
      fetchThemeDetail(themeId);
    },
    [fetchThemeDetail],
  );

  const handleSelectEvent = useCallback(
    (eventId: string, fromThemeId: string | null) => {
      themeAbortRef.current?.abort();
      setSelection({ kind: 'event', eventId, fromThemeId });
      fetchEventDetail(eventId);
    },
    [fetchEventDetail],
  );

  const handleReload = useCallback(() => {
    setReloadNonce((n) => n + 1);
  }, []);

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
        active={active}
        graphState={graphState}
        switcher={switcher}
        onFindRecord={onFindRecord}
        onSearchAll={onSearchAll}
        themePhase={phase}
        onRetryThemes={retryThemes}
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
        onCloseInspector={clearDetails}
        onRetryTheme={fetchThemeDetail}
        onRetryEvent={fetchEventDetail}
        onOpenOriginal={(source, sessionId, messageId) =>
          setOriginalTarget({ source, sessionId, messageId })
        }
      />

      {active && originalTarget && graphState.data?.state === 'ready' ? createPortal(
        <OriginalDialogueModal
          source={originalTarget.source}
          sessionId={originalTarget.sessionId}
          messageId={originalTarget.messageId}
          onClose={() => setOriginalTarget(null)}
        />,
        document.fullscreenElement ?? document.body,
      ) : null}
    </>
  );
}
