import { useEffect, useLayoutEffect, useMemo, useRef, useState } from 'react';
import {
  BROWSE_KINDS,
  DEFAULT_FILTERS,
  filterMemories,
  formatAbsoluteTime,
  kindLabel,
  LIMIT_OPTIONS,
  OBJECT_KIND_LABELS,
  OBJECT_KINDS,
  openRelationship,
  originLabel,
  relationshipHref,
  SEARCH_MAX_LENGTH,
  sortByCreatedDesc,
  SOURCE_OPTIONS,
  sourceLabel,
  VISIBILITY_LABEL,
  visibilityLabel,
  type MemoryFilters,
  type MemoryHandlers,
  type SectionState,
  type TombstoneFlags,
} from '../../memory/memoryHelpers';
import type {
  MemoryImportSourceFilter,
  MemoryInclude,
  MemoryListResponse,
  MemoryObject,
  MemoryObjectKind,
} from '../../types';
import { ArrowLeftIcon, RefreshIcon } from '../Icons';
import { MemoryFocusLens } from '../MemoryFocusLens';
import { MemoryImportPanel } from '../MemoryImport';
import {
  buildStarChartModel,
  MemoryStarMapCanvas,
  MonthWheel,
  STAR_CARD_H,
  STAR_CARD_W,
  starAffinity,
  type StarNode,
} from '../MemoryStarMap';
import { LoadingLines, SectionError } from './MemoryFeedback';
import { historyStatus, MemoryInspector, type CorrectionDraft } from './MemoryInspector';

export interface MemoryListSectionProps {
  state: SectionState<MemoryListResponse>;
  include: MemoryInclude | null;
  flags: TombstoneFlags;
  onFlagsChange: (flags: TombstoneFlags) => void;
  limit: number;
  onLimitChange: (limit: number) => void;
  filters: MemoryFilters;
  onFiltersChange: (filters: MemoryFilters) => void;
  handlers: MemoryHandlers;
  onReload: () => void;
  source?: MemoryImportSourceFilter | null;
  onSourceChange?: (source: MemoryImportSourceFilter | null) => void;
  objectId?: string | null;
  objects?: MemoryObject[];
  objectDirectoryStatus?: 'idle' | 'loading' | 'ready' | 'error';
  onRequestObjects?: () => void;
  onRetryObjects?: () => void;
  onObjectChange?: (objectId: string | null) => void;
  search?: string;
  onSearchChange?: (search: string) => void;
  onLoadMore?: () => void;
  loadingMore?: boolean;
  importPanelOpen?: boolean;
  onToggleImport?: () => void;
  onCloseImport?: () => void;
  defaultView?: 'stars' | 'list';
}

function emptyHeading(data: MemoryListResponse, include: MemoryInclude | null): string {
  if (data.extraction?.state === 'purging') return '记忆正在清理';
  return include ? '当前范围内没有条目' : '没有现行记忆';
}

function libraryEmptyNote(data: MemoryListResponse): string {
  switch (data.extraction?.state) {
    case 'purging':
      return '记忆正在清理。';
    case 'pending':
      return '对话已排队，等待提炼。';
    case 'in_flight':
      return '后台正在提炼，稍后可以刷新查看。';
    case 'retrying':
      return '最近一次提炼未完成，后台会重试。';
    case 'dead':
      return '最近一次提炼失败，可在日志查看原因。';
    case 'done':
      return '最近的提炼任务已结束，当前没有现行条目。';
    default:
      return data.extraction === null
        ? '当前账号还没有记忆提炼任务。其他渠道的记录需先在「关系」中绑定本人。'
        : '默认不含已撤回或已归档的条目。';
  }
}

export function MemoryListSection({
  state,
  include,
  flags,
  onFlagsChange,
  limit,
  onLimitChange,
  filters,
  onFiltersChange,
  handlers,
  onReload,
  source,
  onSourceChange = () => {},
  objectId = null,
  objects = [],
  objectDirectoryStatus = 'idle',
  onRequestObjects,
  onRetryObjects,
  onObjectChange = () => {},
  search = '',
  onSearchChange = () => {},
  onLoadMore = () => {},
  loadingMore = false,
  importPanelOpen = false,
  onToggleImport,
  onCloseImport = () => {},
  defaultView = 'list',
}: MemoryListSectionProps): React.ReactElement {
  const [scope, setScope] = useState('');
  const [selectedId, setSelectedId] = useState<string | null>(null);
  const [surface, setSurface] = useState<'browse' | 'lens' | 'detail'>('browse');
  const [pendingTargetId, setPendingTargetId] = useState<string | null>(null);
  const [showFilters, setShowFilters] = useState(false);

  useEffect(() => {
    if (showFilters || surface === 'detail') onRequestObjects?.();
  }, [onRequestObjects, showFilters, surface]);

  const [selectedView, setView] = useState<'stars' | 'list'>(defaultView);
  const recordsOnly = state.data?.gist_mode === 'active' || state.data?.gist_mode === 'records';
  const view = recordsOnly ? 'list' : selectedView;
  useEffect(() => {
    if (defaultView === 'list') setView('list');
  }, [defaultView]);

  const [month, setMonth] = useState<number | null>(null);
  const correctionDraft = useRef<CorrectionDraft | null>(null);
  const sectionRef = useRef<HTMLElement>(null);
  const headingRef = useRef<HTMLHeadingElement>(null);
  const searchRef = useRef<HTMLInputElement>(null);
  const starViewport = useRef<HTMLDivElement>(null);
  const listRowsRef = useRef<HTMLUListElement>(null);
  const rowElement = useRef<HTMLButtonElement | null>(null);
  const [wideForLens, setWideForLens] = useState(true);
  const restoreFocus = useRef(false);
  const scrollRestoreRef = useRef<{
    pageTop: number;
    starLeft: number;
    starTop: number;
    listTop: number;
  } | null>(null);

  // Chromium native search clear button triggers 'search' event without firing 'change'.
  const onSearchChangeRef = useRef(onSearchChange);
  onSearchChangeRef.current = onSearchChange;
  useEffect(() => {
    const input = searchRef.current;
    if (!input) return undefined;
    const sync = () => {
      onSearchChangeRef.current(input.value);
      setSelectedId(null);
      setSurface('browse');
    };
    input.addEventListener('search', sync);
    return () => input.removeEventListener('search', sync);
  }, []);

  const data = state.status === 'ok' ? state.data : null;
  const fetched = useMemo(() => data?.memories ?? [], [data]);
  const trimmedSearch = search.trim();

  const filtered = useMemo(
    () =>
      sortByCreatedDesc(
        filterMemories(fetched, filters).filter((row) => !scope || row.visibility === scope),
      ),
    [fetched, filters, scope],
  );

  const chartModel = useMemo(
    () => (view === 'stars' && filtered.length
      ? buildStarChartModel(filtered, kindLabel, originLabel, visibilityLabel)
      : null),
    [view, filtered],
  );
  const activeMonth = month !== null && chartModel?.monthCounts[month] ? month : null;
  const defaultRow = view === 'stars' ? (chartModel?.nodes[0]?.row ?? filtered[0]) : filtered[0];
  const selected = selectedId ? filtered.find((row) => row.memory_id === selectedId) : defaultRow;
  const hasSelection = Boolean(selectedId && selected);
  const focusRow = view === 'stars' && wideForLens && surface !== 'browse' && hasSelection ? selected : null;
  const affinity = focusRow && chartModel ? starAffinity(chartModel, focusRow.memory_id) : null;
  const detailOpen = hasSelection && (surface === 'detail' || (surface === 'lens' && !wideForLens));
  const showInspector = view === 'list' || detailOpen;

  const matchingScopeOptions = [...new Set(fetched.map((row) => row.visibility).filter(Boolean))];
  const scopes = Object.keys(VISIBILITY_LABEL).concat(
    matchingScopeOptions.filter((value) => !(value in VISIBILITY_LABEL)),
  );
  const activeObject = objects.find((item) => item.entity_id === objectId) ?? null;
  const activeFilterCount =
    Number(filters.range !== 'all') +
    Number((filters.originScope ?? 'all') !== 'all') +
    Number(Boolean(scope)) +
    Number(Boolean(objectId)) +
    Number(flags.retracted) +
    Number(flags.archived) +
    Number(limit !== LIMIT_OPTIONS[0]);
  const narrowedByView = Boolean(
    scope ||
      objectId ||
      filters.kind !== 'all' ||
      filters.range !== 'all' ||
      (filters.originScope ?? 'all') !== 'all',
  );
  const matchTotal = data?.total ?? 0;
  const canPage = Boolean(
    trimmedSearch ||
      source ||
      objectId ||
      filters.kind !== 'all' ||
      (filters.originScope && filters.originScope !== 'all'),
  );

  useEffect(() => {
    const query = window.matchMedia('(min-width: 761px)');
    const sync = () => setWideForLens(query.matches);
    sync();
    query.addEventListener('change', sync);
    return () => query.removeEventListener('change', sync);
  }, []);

  useEffect(() => {
    if (!pendingTargetId) return;
    if (filtered.some((row) => row.memory_id === pendingTargetId)) {
      setSelectedId(pendingTargetId);
      setSurface('detail');
      setPendingTargetId(null);
    }
  }, [filtered, pendingTargetId]);

  useLayoutEffect(() => {
    if (detailOpen) {
      headingRef.current?.focus();
    } else if (surface === 'browse' && restoreFocus.current) {
      restoreFocus.current = false;
      const saved = scrollRestoreRef.current;
      scrollRestoreRef.current = null;
      if (saved) {
        const pageEl = sectionRef.current?.closest('.page');
        if (pageEl) pageEl.scrollTop = saved.pageTop;
        if (starViewport.current) {
          starViewport.current.scrollLeft = saved.starLeft;
          starViewport.current.scrollTop = saved.starTop;
        }
        if (listRowsRef.current) listRowsRef.current.scrollTop = saved.listTop;
      }
      const origin = rowElement.current;
      const card =
        selectedId &&
        sectionRef.current?.querySelector<HTMLButtonElement>(
          `button[data-memory-id="${CSS.escape(selectedId)}"]`,
        );
      (origin?.isConnected ? origin : card || searchRef.current)?.focus({ preventScroll: true });
    }
  }, [detailOpen, surface, selectedId]);

  const captureScroll = () => {
    const pageEl = sectionRef.current?.closest('.page');
    scrollRestoreRef.current = {
      pageTop: pageEl?.scrollTop ?? 0,
      starLeft: starViewport.current?.scrollLeft ?? 0,
      starTop: starViewport.current?.scrollTop ?? 0,
      listTop: listRowsRef.current?.scrollTop ?? 0,
    };
  };

  const goBack = () => {
    restoreFocus.current = true;
    setSurface('browse');
  };

  const afterMutation = (nextId?: string | null) => {
    correctionDraft.current = null;
    if (nextId) {
      setSelectedId(nextId);
      setPendingTargetId(nextId);
    } else {
      restoreFocus.current = true;
      setSurface('browse');
      setSelectedId(null);
    }
  };

  const selectRow = (id: string, trigger: HTMLButtonElement) => {
    captureScroll();
    rowElement.current = trigger;
    if (selectedId === id && surface === 'detail') {
      headingRef.current?.focus();
    } else {
      setSelectedId(id);
      setSurface(view === 'stars' && wideForLens ? 'lens' : 'detail');
    }
  };

  const revealStar = (node: StarNode) => {
    const viewport = starViewport.current;
    if (!viewport) return;
    viewport.scrollTo({
      left: Math.max(0, node.xPx + (STAR_CARD_W - viewport.clientWidth) / 2),
      top: Math.max(0, node.yPx + (STAR_CARD_H - viewport.clientHeight) / 2),
      behavior: 'auto',
    });
  };

  const selectMonth = (next: number | null) => {
    setMonth(next);
    if (next === null) return;
    const node = chartModel?.nodes.find((item) => item.month === next);
    if (node) revealStar(node);
  };

  useEffect(() => {
    if (view !== 'stars') return undefined;
    const node = selectedId ? chartModel?.nodeMap[selectedId] : chartModel?.nodes[0];
    if (!node) return undefined;
    const frame = requestAnimationFrame(() => revealStar(node));
    return () => cancelAnimationFrame(frame);
  }, [view, chartModel, selectedId]);

  const switchView = (next: 'stars' | 'list') => {
    setView(next);
    setSurface('browse');
  };

  const clearDiscovery = () => {
    onSearchChange('');
    setScope('');
    onFiltersChange(DEFAULT_FILTERS);
    onObjectChange(null);
    setSelectedId(null);
    setSurface('browse');
    searchRef.current?.focus();
  };

  const selectedFromHistory = (id: string) => {
    if (!filtered.some((row) => row.memory_id === id)) {
      setScope('');
      onFiltersChange(DEFAULT_FILTERS);
    }
    const node = chartModel?.nodeMap[id];
    if (node) {
      setMonth(node.month);
      revealStar(node);
    }
    setSelectedId(id);
    setSurface('detail');
  };

  const loadHistoryAndSelect = (id: string) => {
    setScope('');
    onFiltersChange(DEFAULT_FILTERS);
    if (!flags.retracted || !flags.archived) {
      onFlagsChange({ retracted: true, archived: true });
    }
    setPendingTargetId(id);
  };

  return (
    <section
      ref={sectionRef}
      className={`mem-workspace${view === 'stars' ? ' mem-workspace--stars' : ''}${
        detailOpen || importPanelOpen ? ' mem-workspace--reading' : ''
      }`}
      aria-label="长期记忆库"
      data-testid="mem-list"
    >
      <div className="mem-index">
        <header className="mem-index__head">
          <h2>{recordsOnly ? '记忆记录' : '长期记忆'}</h2>
          <div className="mem-index__head-actions">
            {!recordsOnly && <div className="mem-view-switch" role="group" aria-label="记忆视图">
              <button type="button" aria-pressed={view === 'stars'} onClick={() => switchView('stars')}>
                按月查看
              </button>
              <button type="button" aria-pressed={view === 'list'} onClick={() => switchView('list')}>
                列表
              </button>
            </div>}
            {onToggleImport && <button
              type="button"
              className="button button--small"
              data-testid="mem-import-entry"
              aria-expanded={importPanelOpen}
              onClick={onToggleImport}
            >
              导入旧记忆
            </button>}
            {data ? (
              <button
                type="button"
                className="ghost-button mem-index__refresh"
                onClick={onReload}
                aria-label="刷新记忆库"
              >
                <RefreshIcon size={15} />
              </button>
            ) : null}
          </div>
        </header>

        <div className="mem-index__tools">
          <label className="mem-search">
            <svg aria-hidden="true" viewBox="0 0 24 24" fill="none" stroke="currentColor" strokeWidth="1.7" width="18" height="18">
              <circle cx="10.5" cy="10.5" r="6" />
              <path d="m15 15 5 5" strokeLinecap="round" />
            </svg>
            <input
              ref={searchRef}
              type="search"
              value={search}
              maxLength={SEARCH_MAX_LENGTH}
              data-testid="mem-search"
              onChange={(event) => {
                onSearchChange(event.target.value);
                setSelectedId(null);
              }}
              onKeyDown={(event) => {
                if (event.key === 'Escape' && search) {
                  event.preventDefault();
                  onSearchChange('');
                  setSelectedId(null);
                }
              }}
              aria-label="搜索记忆库"
              placeholder="搜索记忆库"
            />
          </label>
          <button
            type="button"
            className="button button--small mem-index__filter"
            aria-expanded={showFilters}
            aria-controls="mem-discovery-filters"
            onClick={() => setShowFilters((value) => !value)}
          >
            筛选{activeFilterCount ? ` · ${activeFilterCount}` : null}
          </button>
        </div>

        <div className="mem-kinds" role="group" aria-label="记忆类型">
          {BROWSE_KINDS.map(({ value, label }) => (
            <button
              key={value}
              type="button"
              aria-pressed={filters.kind === value}
              onClick={() => {
                onFiltersChange({ ...filters, kind: value });
                setSelectedId(null);
              }}
            >
              {label}
            </button>
          ))}
        </div>

        {activeObject ? (
          <div className="mem-object-active" data-testid="mem-object-active">
            <span>按对象看 · {activeObject.name}</span>
            <span className="mem-object-active__actions">
              {activeObject.kind === 'person' ? (
                <a
                  className="mem-text-button"
                  href={relationshipHref(activeObject.name)}
                  data-testid="mem-open-relationship"
                  onClick={(event) => openRelationship(event, activeObject.name)}
                >
                  关系档案 →
                </a>
              ) : null}
              <button
                type="button"
                onClick={() => {
                  onObjectChange(null);
                  setSelectedId(null);
                }}
              >
                清除
              </button>
            </span>
          </div>
        ) : null}

        <div className="mem-facet-panel" id="mem-discovery-filters" hidden={!showFilters}>
          <div className="mem-facet-panel__fields">
            <label className="mem-field mem-field--wide">
              <span>按对象看</span>
              <select
                aria-label="按对象看"
                aria-busy={objectDirectoryStatus === 'loading'}
                value={objectId ?? ''}
                disabled={objectDirectoryStatus === 'loading'}
                onChange={(event) => {
                  onObjectChange(event.target.value || null);
                  setSelectedId(null);
                  setShowFilters(false);
                }}
              >
                <option value="">全部对象</option>
                {objects.some((item) => item.kind === 'self') ? <option value="self">她自己</option> : null}
                {[...OBJECT_KINDS, 'other'].map((kind) => {
                  const choices = objects.filter((item) => item.kind === kind);
                  if (!choices.length) return null;
                  const names = new Map<string, number>();
                  for (const choice of choices) names.set(choice.name, (names.get(choice.name) ?? 0) + 1);
                  return (
                    <optgroup key={kind} label={kind === 'other' ? '其他' : OBJECT_KIND_LABELS[kind as MemoryObjectKind]}>
                      {choices.map((item) => (
                        <option key={item.entity_id} value={item.entity_id}>
                          {item.name} · {item.count} 条
                          {(names.get(item.name) ?? 0) > 1 ? ` · ${formatAbsoluteTime(item.last_recorded_at)}` : ''}
                        </option>
                      ))}
                    </optgroup>
                  );
                })}
              </select>
              {objectDirectoryStatus === 'loading' ? <small role="status">正在读取对象…</small> : null}
              {objectDirectoryStatus === 'error' ? (
                <button type="button" onClick={onRetryObjects}>
                  重试读取对象
                </button>
              ) : null}
            </label>
            <label className="mem-field">
              <span>记下时间（本批）</span>
              <select
                value={filters.range}
                onChange={(event) => {
                  const value = event.target.value;
                  onFiltersChange({ ...filters, range: value === '7d' || value === '30d' ? value : 'all' });
                  setSelectedId(null);
                }}
              >
                <option value="all">全部时间</option>
                <option value="7d">最近 7 天</option>
                <option value="30d">最近 30 天</option>
              </select>
            </label>
            <label className="mem-field">
              <span>会话</span>
              <select
                value={filters.originScope ?? 'all'}
                onChange={(event) => {
                  const value = event.target.value;
                  onFiltersChange({
                    ...filters,
                    originScope: value === 'private' || value === 'group' ? value : 'all',
                  });
                  setSelectedId(null);
                }}
              >
                <option value="all">全部记忆</option>
                <option value="private">仅私聊</option>
                <option value="group">仅群聊</option>
              </select>
            </label>
            <label className="mem-field">
              <span>可见范围（本批）</span>
              <select
                value={scope}
                onChange={(event) => {
                  setScope(event.target.value);
                  setSelectedId(null);
                }}
              >
                <option value="">全部范围</option>
                {scopes.map((option) => (
                  <option key={option} value={option}>
                    {visibilityLabel(option)}
                  </option>
                ))}
              </select>
            </label>
            <label className="mem-field">
              <span>加载上限</span>
              <select
                value={limit}
                onChange={(event) => {
                  onLimitChange(Number(event.target.value));
                  setSelectedId(null);
                }}
              >
                {LIMIT_OPTIONS.map((option) => (
                  <option key={option} value={option}>
                    {option} 条
                  </option>
                ))}
              </select>
            </label>
            <label className="mem-field">
              <span>来源</span>
              <select
                aria-label="按来源筛选"
                data-testid="mem-source"
                value={source ?? ''}
                onChange={(event) => {
                  const value = event.target.value;
                  onSourceChange(SOURCE_OPTIONS.find(option => option.value === value)?.value ?? null);
                  setSelectedId(null);
                }}
              >
                {SOURCE_OPTIONS.map((option) => (
                  <option key={option.label} value={option.value ?? ''}>
                    {option.label}
                  </option>
                ))}
              </select>
            </label>
          </div>
          <fieldset className="mem-history-switches">
            <legend>同时加载历史条目</legend>
            <label className="mem-check">
              <input
                type="checkbox"
                checked={flags.retracted}
                onChange={(event) => {
                  onFlagsChange({ ...flags, retracted: event.target.checked });
                  setSelectedId(null);
                }}
              />
              显示已撤回
            </label>
            <label className="mem-check">
              <input
                type="checkbox"
                checked={flags.archived}
                onChange={(event) => {
                  onFlagsChange({ ...flags, archived: event.target.checked });
                  setSelectedId(null);
                }}
              />
              显示已归档
            </label>
          </fieldset>
        </div>

        {state.status === 'loading' ? <LoadingLines label="正在读取记忆列表…" /> : null}
        {state.status === 'error' ? (
          <SectionError title="记忆列表" resource="list" error={state.error} onRetry={onReload} />
        ) : null}
        {data ? (
          <>
            <div className="mem-index__count" role="status" data-testid="mem-list-count">
              <span>
                {trimmedSearch
                  ? `匹配 ${matchTotal} 条 · 已取回 ${fetched.length} 条`
                  : `已加载 ${fetched.length} 条${narrowedByView ? ` · 命中 ${matchTotal} 条` : ''}`}
                {narrowedByView ? <> · 当前筛选 {filtered.length} 条</> : null}
                {view === 'stars' && chartModel?.unknownDateCount
                  ? <> · {chartModel.unknownDateCount} 条发生日期未知</>
                  : null}
              </span>
              <span>
                {source ? sourceLabel(source) : include ? '包含历史' : '仅现行条目'}
                {view === 'list' ? ' · 按记下时间' : ' · 按发生 / 记下时间'}
              </span>
            </div>
            {data.has_more ? (
              <p className="mem-index__boundary" data-testid="mem-limit-notice">
                还有 {Math.max(0, data.total - fetched.length)} 条未取回。
                {canPage ? (
                  <>
                    {' '}
                    <button
                      type="button"
                      className="mem-text-button"
                      data-testid="mem-load-more"
                      disabled={loadingMore}
                      onClick={onLoadMore}
                    >
                      {loadingMore ? '正在加载…' : '加载更早的记忆'}
                    </button>
                  </>
                ) : limit < 200 ? (
                  <>
                    {' '}
                    <button
                      type="button"
                      className="mem-text-button"
                      onClick={() => {
                        onLimitChange(200);
                        setSelectedId(null);
                      }}
                    >
                      加载最近 200 条
                    </button>
                  </>
                ) : (
                  ' 接口单次最多返回 200 条；输入搜索词可以继续往更早的记录里找。'
                )}
              </p>
            ) : null}
            {fetched.length === 0 ? (
              trimmedSearch ? (
                <div className="mem-index__empty" data-testid="mem-search-empty">
                  <strong>
                    {data.extraction?.state === 'purging' ? '记忆正在清理' : `没有匹配「${trimmedSearch}」的记忆`}
                  </strong>
                  <p>
                    {data.extraction?.state === 'purging'
                      ? '记忆正在清理，清理完成后才能查看。'
                      : source
                        ? `当前只看${sourceLabel(source)}。换个词，或把来源放宽到全部来源。`
                        : '换个词试试；多个词用空格分开，每个词都要出现。'}
                  </p>
                  <button type="button" className="mem-text-button" onClick={clearDiscovery}>
                    清除搜索
                  </button>
                </div>
              ) : (
                <div className="mem-index__empty" data-testid="mem-list-empty">
                  <strong>{emptyHeading(data, include)}</strong>
                  <p>{include ? '可以调整历史记录和加载范围。' : libraryEmptyNote(data)}</p>
                  <button type="button" className="mem-text-button" onClick={() => setShowFilters(true)}>
                    查看筛选选项
                  </button>
                </div>
              )
            ) : filtered.length === 0 ? (
              <div className="mem-index__empty" data-testid="mem-filter-empty">
                <strong>
                  {trimmedSearch
                    ? `匹配「${trimmedSearch}」的 ${matchTotal} 条都落在当前筛选之外`
                    : '这批记忆里没有匹配项'}
                </strong>
                <p>试试放宽类型、时间或可见范围。</p>
                <button type="button" className="mem-text-button" onClick={clearDiscovery}>
                  清除搜索和筛选
                </button>
              </div>
            ) : view === 'stars' && chartModel ? (
              <div className="mem-star-atlas">
                <aside className="mem-star-rail" aria-label="月令环">
                  <MonthWheel
                    monthCounts={chartModel.monthCounts}
                    crossYearMonths={chartModel.crossYearMonths}
                    sameYearMonths={chartModel.sameYearMonths}
                    monthYears={chartModel.monthYears}
                    activeMonth={activeMonth}
                    onSelectMonth={selectMonth}
                  />
                  <p className="mem-star-rail__hint">同月只表示日期关系，不表示同一件事。</p>
                </aside>
                <div className="mem-star-main">
                  <div className="mem-star-toolbar">
                    <span className="mem-star-title">发生与记下时间</span>
                    <div className="mem-star-legend" aria-label="星图连线依据">
                      <span className="mem-star-legend__correction">纠正链</span>
                      <span className="mem-star-legend__source">同源事件</span>
                      <span className="mem-star-legend__cross">跨年同月</span>
                      <span className="mem-star-legend__same">同年同月</span>
                    </div>
                  </div>
                  <div className="mem-star-viewport" role="region" aria-label="按月查看记忆" tabIndex={0} ref={starViewport}>
                    <MemoryStarMapCanvas
                      model={chartModel}
                      selectedId={selected?.memory_id ?? null}
                      activeMonth={activeMonth}
                      focusMode={Boolean(focusRow)}
                      kindText={kindLabel}
                      originText={originLabel}
                      statusText={historyStatus}
                      onSelectMemory={(id, nodeMonth, trigger) => {
                        setMonth(nodeMonth);
                        selectRow(id, trigger);
                        const node = chartModel.nodeMap[id];
                        if (node && wideForLens) requestAnimationFrame(() => revealStar(node));
                      }}
                      focusOverlay={
                        focusRow && affinity ? (
                          <MemoryFocusLens
                            key={focusRow.memory_id}
                            model={chartModel}
                            affinity={affinity}
                            row={focusRow}
                            kindText={kindLabel}
                            originText={originLabel}
                            statusText={historyStatus}
                            onSelectMemory={(id) => {
                              const node = chartModel.nodeMap[id];
                              if (node) {
                                setMonth(node.month);
                                revealStar(node);
                              }
                              setSelectedId(id);
                            }}
                            onOpenDetail={() => setSurface('detail')}
                            onClose={goBack}
                          />
                        ) : null
                      }
                    />
                  </div>
                </div>
              </div>
            ) : (
              <ul className="mem-index__rows" ref={listRowsRef} aria-label="记忆列表" data-testid="mem-results">
                {filtered.map((row) => {
                  const status = historyStatus(row);
                  return (
                    <li key={row.memory_id}>
                      <button
                        type="button"
                        className="mem-record"
                        data-memory-id={row.memory_id}
                        aria-current={selected?.memory_id === row.memory_id ? 'true' : undefined}
                        onClick={(event) => selectRow(row.memory_id, event.currentTarget)}
                      >
                        <span className="mem-record__top">
                          <span>{kindLabel(row.kind)}</span>
                          <time dateTime={row.created_at ?? undefined}>{formatAbsoluteTime(row.created_at)}</time>
                        </span>
                        <span className="mem-record__preview">{row.text}</span>
                        <span className="mem-record__meta">
                          <span>{originLabel(row.origin)}</span>
                          <span>{visibilityLabel(row.visibility)}</span>
                          {row.pinned ? <span className="mem-record__status mem-record__status--pinned">固定</span> : null}
                          {row.import_source ? <span className="mem-record__status">
                            {row.import_source.source === 'astrbot_livingmemory' ? 'LivingMemory' : 'AstrBot'}
                          </span> : null}
                          {status ? <span className="mem-record__status">{status}</span> : null}
                        </span>
                      </button>
                    </li>
                  );
                })}
              </ul>
            )}
          </>
        ) : null}
      </div>

      <div className="mem-workspace__detail" hidden={!showInspector && !importPanelOpen}>
        {selected && !importPanelOpen && showInspector ? (
          <MemoryInspector
            key={selected.memory_id}
            row={selected}
            loaded={fetched}
            chartModel={chartModel}
            relatedRows={filtered}
            correctionDraft={correctionDraft}
            backLabel={view === 'stars' ? '回到按月查看' : '回到列表'}
            headingRef={headingRef}
            handlers={handlers}
            objects={objects}
            onBack={goBack}
            onSelect={selectedFromHistory}
            onLoadHistoryAndSelect={loadHistoryAndSelect}
            onChanged={afterMutation}
            onSelectObject={(id) => {
              goBack();
              onObjectChange(id);
              setSelectedId(null);
            }}
          />
        ) : data && !importPanelOpen && showInspector ? (
          <div className="mem-inspector mem-inspector--empty">
            <span className="mem-inspector__placeholder" aria-hidden="true">
              ◇
            </span>
            <strong>选择一条记忆</strong>
            <p>查看完整内容、来源和可见范围。</p>
          </div>
        ) : null}
        {importPanelOpen ? (
          <>
            <button
              type="button"
              className="ghost-button mem-inspector__back"
              data-testid="import-back"
              onClick={() => {
                onCloseImport();
                onReload();
              }}
            >
              <ArrowLeftIcon size={15} /> 回到记忆库
            </button>
            <MemoryImportPanel
              onCommitted={onReload}
              onViewImported={(filter) => {
                onSourceChange(filter);
                onReload();
                onCloseImport();
              }}
              onClose={() => {
                onCloseImport();
                onReload();
              }}
            />
          </>
        ) : null}
      </div>
    </section>
  );
}
