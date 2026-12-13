import { useCallback, useEffect, useMemo, useReducer, useRef, useState } from 'react';
import { api } from '../../api';
import { explainError } from '../../errors';
import {
  forgetReducer,
  INITIAL_FORGET,
  isForgetAccepted,
  pollForgetProgress,
  PURGE_POLL_INTERVAL_MS,
  PURGE_POLL_MAX_ATTEMPTS,
  type ForgetAction,
  type ForgetState,
} from '../../memory/forgetMachine';
import {
  DEFAULT_FILTERS,
  includeMode,
  loadingSection,
  memoryQueryFromHref,
  SEARCH_DEBOUNCE_MS,
  type MemoryFilters,
  type MemoryHandlers,
  type MemoryTab,
  type Notice,
  type SectionState,
  type TombstoneFlags,
} from '../../memory/memoryHelpers';
import { navigate, useLocationHref } from '../../route';
import type {
  CoreMemoryListResponse,
  MemoryImportSourceFilter,
  MemoryInclude,
  MemoryListResponse,
  MemoryObject,
  SleepReviewsResponse,
} from '../../types';
import { SleepReviewSection } from '../SleepReview';
import { CoreMemorySection } from './CoreMemorySection';
import { MemoryDangerZone } from './MemoryDangerZone';
import { MemoryListSection } from './MemoryListSection';
import { MemoryInspector } from './MemoryInspector';
import { SectionError, LoadingLines } from './MemoryFeedback';

export interface MemoryContentBodyProps {
  tab?: MemoryTab;
  core: SectionState<CoreMemoryListResponse>;
  list: SectionState<MemoryListResponse>;
  review?: SectionState<SleepReviewsResponse>;
  onReloadReview?: () => void;
  include: MemoryInclude | null;
  flags: TombstoneFlags;
  onFlagsChange: (flags: TombstoneFlags) => void;
  limit: number;
  onLimitChange: (limit: number) => void;
  filters: MemoryFilters;
  onFiltersChange: (filters: MemoryFilters) => void;
  forget: ForgetState;
  onForgetAction: (action: ForgetAction) => void;
  handlers: MemoryHandlers;
  notice: Notice | null;
  onDismissNotice: () => void;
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

export function MemoryContentBody({
  tab = 'content',
  core,
  list,
  review = loadingSection<SleepReviewsResponse>(),
  onReloadReview = () => {},
  include,
  flags,
  onFlagsChange,
  limit,
  onLimitChange,
  filters,
  onFiltersChange,
  forget,
  onForgetAction,
  handlers,
  notice,
  onDismissNotice,
  source = null,
  onSourceChange = () => {},
  objectId = null,
  objects = [],
  objectDirectoryStatus,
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
  defaultView,
}: MemoryContentBodyProps): React.ReactElement {
  return (
    <div className="mem-content">
      {notice ? (
        <div className={`banner ${notice.tone === 'ok' ? 'banner--ok' : 'banner--warn'}`} role="status">
          <span>{notice.text}</span>
          <button type="button" className="ghost-button" onClick={onDismissNotice}>
            关闭
          </button>
        </div>
      ) : null}

      <div hidden={tab !== 'content'}>
        <MemoryListSection
          state={list}
          include={include}
          flags={flags}
          onFlagsChange={onFlagsChange}
          limit={limit}
          onLimitChange={onLimitChange}
          filters={filters}
          onFiltersChange={onFiltersChange}
          handlers={handlers}
          onReload={handlers.reloadList}
          source={source}
          onSourceChange={onSourceChange}
          objectId={objectId}
          objects={objects}
          objectDirectoryStatus={objectDirectoryStatus}
          onRequestObjects={onRequestObjects}
          onRetryObjects={onRetryObjects}
          onObjectChange={onObjectChange}
          search={search}
          onSearchChange={onSearchChange}
          onLoadMore={onLoadMore}
          loadingMore={loadingMore}
          importPanelOpen={importPanelOpen}
          onToggleImport={onToggleImport}
          onCloseImport={onCloseImport}
          defaultView={defaultView}
        />
      </div>
      <div hidden={tab !== 'review'} className="mem-tab-narrow">
        <SleepReviewSection state={review} onReload={onReloadReview} />
      </div>
      <div hidden={tab !== 'core'} className="mem-tab-narrow">
        <CoreMemorySection state={core} handlers={handlers} onReload={handlers.reloadCore} />
      </div>
      <div hidden={tab !== 'privacy'} className="mem-privacy mem-tab-narrow">
        <section className="panel mem-privacy__intro" aria-labelledby="mem-privacy-title">
          <h2 id="mem-privacy-title">隐私与清理</h2>
          <dl className="mem-facts">
            <div>
              <dt>停用核心记忆</dt>
              <dd>停止进入对话，原文仍保留。</dd>
            </div>
            <div>
              <dt>撤回单条记忆</dt>
              <dd>停止参与召回，历史记录仍可查。</dd>
            </div>
            <div>
              <dt>遗忘全部</dt>
              <dd>删除当前账号的记忆及相关派生数据，不可恢复。</dd>
            </div>
          </dl>
        </section>
        <MemoryDangerZone state={forget} dispatch={onForgetAction} handlers={handlers} />
      </div>
    </div>
  );
}

export function MemoryContent({ tab = 'content', importControl, sourceId }: {
  sourceId?: string | null;
  tab?: MemoryTab;
  importControl?: { open: boolean; setOpen: (open: boolean) => void };
}): React.ReactElement {
  const href = useLocationHref();
  const urlQuery = sourceId ? '' : memoryQueryFromHref(href);
  const sourceHeading = useRef<HTMLHeadingElement>(null);
  const urlParams = new URLSearchParams(href.split('?')[1] ?? '');
  const history = sourceId && urlParams.get('history') === '1';
  const urlRawTab = new URLSearchParams(href.split('?')[1] ?? '').get('tab');
  const [core, setCore] = useState<SectionState<CoreMemoryListResponse>>(
    loadingSection<CoreMemoryListResponse>(),
  );
  const [list, setList] = useState<SectionState<MemoryListResponse>>(loadingSection<MemoryListResponse>());
  const [review, setReview] = useState<SectionState<SleepReviewsResponse>>(
    loadingSection<SleepReviewsResponse>(),
  );
  const [flags, setFlags] = useState<TombstoneFlags>({ retracted: false, archived: false });
  const [limit, setLimit] = useState<number>(50);
  const [filters, setFilters] = useState<MemoryFilters>(DEFAULT_FILTERS);
  const [source, setSource] = useState<MemoryImportSourceFilter | null>(null);
  const [objectId, setObjectId] = useState<string | null>(() => sourceId ? null : urlParams.get('object_id'));
  const [objects, setObjects] = useState<MemoryObject[]>([]);
  const [objectDirectoryStatus, setObjectDirectoryStatus] = useState<'idle' | 'loading' | 'ready' | 'error'>(
    'idle',
  );
  const [objectsRequested, setObjectsRequested] = useState(false);
  const [objectsRevision, setObjectsRevision] = useState(0);
  const requestObjects = useCallback(() => setObjectsRequested(true), []);
  const refreshObjects = useCallback(() => setObjectsRevision((n) => n + 1), []);
  const [search, setSearch] = useState(() => urlQuery);
  const lastUrlQueryRef = useRef(urlQuery);

  useEffect(() => {
    if (urlQuery === lastUrlQueryRef.current) return;
    lastUrlQueryRef.current = urlQuery;
    if (urlQuery) {
      setSearch((current) => (current === urlQuery ? current : urlQuery));
    }
  }, [urlQuery]);

  const [localImportOpen, setLocalImportOpen] = useState(false);
  const importOpen = importControl?.open ?? localImportOpen;
  const setImportOpen = importControl?.setOpen ?? setLocalImportOpen;
  const [listBusy, setListBusy] = useState(false);
  const [notice, setNotice] = useState<Notice | null>(null);
  const [forget, dispatchForget] = useReducer(forgetReducer, INITIAL_FORGET);

  const include = history ? 'all' : includeMode(flags);
  const query = search.trim();
  const conversationScope =
    filters.originScope === 'group' || filters.originScope === 'private' ? filters.originScope : null;
  const kind = filters.kind === 'all' ? null : filters.kind;
  const searchParams = { limit, include, source, objectId, conversationScope, kind, q: query,
    memoryId: sourceId ?? undefined };
  const latestQuery = useRef(searchParams);
  latestQuery.current = searchParams;
  const coreRequest = useRef(0);
  const listRequest = useRef(0);
  const listController = useRef<AbortController | null>(null);
  const reviewRequest = useRef(0);
  const listRef = useRef(list);
  listRef.current = list;
  const listBusyRef = useRef(false);
  const listQueryRef = useRef<typeof latestQuery.current | null>(null);

  const loadCore = useCallback(async () => {
    const requestId = ++coreRequest.current;
    setCore((current) => (current.data ? current : loadingSection<CoreMemoryListResponse>()));
    try {
      const data = await api.listCoreMemory();
      if (requestId !== coreRequest.current) return;
      setCore({ status: 'ok', data, error: null });
    } catch (cause) {
      if (requestId !== coreRequest.current) return;
      setCore({ status: 'error', data: null, error: explainError(cause) });
    }
  }, []);

  const loadList = useCallback(async () => {
    const requestId = ++listRequest.current;
    listController.current?.abort();
    const controller = new AbortController();
    listController.current = controller;
    const nextQuery = latestQuery.current;
    listBusyRef.current = true;
    setListBusy(true);
    const loaded = listQueryRef.current;
    setList((current) =>
      current.data &&
      loaded &&
      loaded.memoryId === nextQuery.memoryId &&
      loaded.limit === nextQuery.limit &&
      loaded.include === nextQuery.include &&
      loaded.source === nextQuery.source &&
      loaded.objectId === nextQuery.objectId &&
      loaded.conversationScope === nextQuery.conversationScope &&
      loaded.kind === nextQuery.kind &&
      loaded.q === nextQuery.q
        ? current
        : loadingSection<MemoryListResponse>(),
    );
    try {
      const data = await api.listMemories({ ...nextQuery, signal: controller.signal });
      if (requestId !== listRequest.current) return;
      listQueryRef.current = nextQuery;
      setList({ status: 'ok', data, error: null });
    } catch (cause) {
      if (requestId !== listRequest.current) return;
      setList({ status: 'error', data: null, error: explainError(cause) });
    } finally {
      if (requestId === listRequest.current) {
        listBusyRef.current = false;
        setListBusy(false);
      }
    }
  }, []);

  const loadMore = useCallback(async () => {
    const nextQuery = latestQuery.current;
    const current = listRef.current.data;
    const loaded = listQueryRef.current;
    if (
      (!nextQuery.q &&
        !nextQuery.source &&
        !nextQuery.objectId &&
        !nextQuery.conversationScope &&
        !nextQuery.kind) ||
      !current?.has_more ||
      listBusyRef.current ||
      !loaded ||
      loaded.source !== nextQuery.source ||
      loaded.limit !== nextQuery.limit ||
      loaded.include !== nextQuery.include ||
      loaded.objectId !== nextQuery.objectId ||
      loaded.conversationScope !== nextQuery.conversationScope ||
      loaded.kind !== nextQuery.kind ||
      loaded.q !== nextQuery.q
    ) {
      return;
    }
    const offset = current.memories.length;
    const requestId = ++listRequest.current;
    listController.current?.abort();
    const controller = new AbortController();
    listController.current = controller;
    listBusyRef.current = true;
    setListBusy(true);
    try {
      const next = await api.listMemories({ ...nextQuery, offset, signal: controller.signal });
      if (requestId !== listRequest.current) return;
      listQueryRef.current = nextQuery;
      setList((state) =>
        state.data
          ? {
              status: 'ok',
              data: {
                ...next,
                memories: [...state.data.memories, ...next.memories],
                offset: state.data.offset,
              },
              error: null,
            }
          : { status: 'ok', data: next, error: null },
      );
    } catch (cause) {
      if (requestId !== listRequest.current) return;
      setNotice({ tone: 'warn', text: `加载更早的记忆失败：${explainError(cause).reason}` });
    } finally {
      if (requestId === listRequest.current) {
        listBusyRef.current = false;
        setListBusy(false);
      }
    }
  }, []);

  useEffect(() => {
    if (tab === 'core') void loadCore();
    else setCore(loadingSection<CoreMemoryListResponse>());
    return () => { ++coreRequest.current; };
  }, [loadCore, tab]);

  useEffect(() => {
    if (tab !== 'content') {
      setList(loadingSection<MemoryListResponse>());
      setObjects([]);
      return;
    }
    let cancelled = false;
    const start = () => { if (!cancelled) void loadList(); };
    const timer = query ? setTimeout(start, SEARCH_DEBOUNCE_MS) : undefined;
    if (!query) queueMicrotask(start);
    return () => {
      cancelled = true;
      clearTimeout(timer);
      ++listRequest.current;
      listController.current?.abort();
      listBusyRef.current = false;
      setListBusy(false);
    };
  }, [loadList, query, limit, include, source, objectId, conversationScope, kind, tab, sourceId]);

  useEffect(() => {
    if (tab !== 'content' || (!objectsRequested && !sourceId)) return undefined;
    const controller = new AbortController();
    setObjectDirectoryStatus('loading');
    api
      .listMemoryObjects(controller.signal)
      .then((data) => {
        if (controller.signal.aborted) return;
        setObjects(data.objects);
        setObjectDirectoryStatus('ready');
      })
      .catch(() => {
        if (controller.signal.aborted) return;
        setObjects([]);
        setObjectDirectoryStatus('error');
      });
    return () => controller.abort();
  }, [tab, objectsRequested, objectsRevision, sourceId]);

  useEffect(() => {
    listBusyRef.current = false;
    setListBusy(false);
  }, [query]);

  const loadReview = useCallback(async () => {
    const requestId = ++reviewRequest.current;
    setReview(loadingSection<SleepReviewsResponse>());
    try {
      const data = await api.sleepReviews();
      if (requestId !== reviewRequest.current) return;
      setReview({ status: 'ok', data, error: null });
    } catch (cause) {
      if (requestId !== reviewRequest.current) return;
      setReview({ status: 'error', data: null, error: explainError(cause) });
    }
  }, []);

  useEffect(() => {
    if (tab !== 'review') return;
    void loadReview();
    // 回顾的可读范围以最新一次读取为准。离开时移除原话并使在途请求失效。
    return () => {
      reviewRequest.current++;
      setReview(loadingSection<SleepReviewsResponse>());
    };
  }, [loadReview, tab]);

  const reviewReload = useCallback(() => {
    void loadReview();
  }, [loadReview]);

  const handlers: MemoryHandlers = useMemo(
    () => ({
      readSource: api.readMemorySource,
      readActivitySource: api.readMemoryActivitySource,
      async setPin(memoryId, pinned) {
        await api.setMemoryPin(memoryId, pinned);
        setNotice({ tone: 'ok', text: pinned ? '已固定为核心记忆。' : '已取消固定。' });
        await loadList();
      },
      async annotateObject(memoryId, input) {
        await api.annotateMemoryObject(memoryId, input);
        refreshObjects();
        setNotice({ tone: 'ok', text: '已保存对象。' });
        await loadList();
      },
      async forgetSource(memoryId) {
        await api.forgetMemorySource(memoryId);
        refreshObjects();
        setNotice({ tone: 'ok', text: '已遗忘该来源的记忆及其关联。' });
        await loadList();
      },
      async retract(memoryId, reason) {
        await api.retractMemory(memoryId, reason);
        refreshObjects();
        setNotice({
          tone: 'ok',
          text: '已撤回，不再参与召回。可在「筛选 → 显示已撤回」中查看。',
        });
        await loadList();
      },
      async supersede(memoryId, text, reason) {
        const result = await api.supersedeMemory(memoryId, text, reason);
        setNotice({
          tone: 'ok',
          text: '纠正已保存。旧条目退出召回，可在历史记录中查看。',
        });
        // A source correction opens the replacement by its ID, which already
        // reloads both the record and the object catalogue for the new route.
        if (sourceId !== memoryId || !result?.memory_id || result.memory_id === memoryId) {
          refreshObjects();
          await loadList();
        }
        return result?.memory_id;
      },
      async saveCore(input, meta) {
        await api.upsertCoreMemory(input);
        setNotice({
          tone: 'ok',
          text: meta.overwrote
            ? `已覆盖核心记忆「${input.label}」（同名标签不会重复创建）。`
            : `已保存核心记忆「${input.label}」。`,
        });
        await loadCore();
      },
      async deleteCore(item) {
        await api.deleteCoreMemory(item.core_id);
        setNotice({
          tone: 'ok',
          text: `已停用核心记忆「${item.label}」（软删除：停用后不再带入对话）。`,
        });
        await loadCore();
      },
      async forget() {
        const result = await api.forgetAllMemories();
        setObjects([]);
        refreshObjects();
        setNotice({
          tone: 'warn',
          text: isForgetAccepted(result)
            ? '删除请求已受理：正在后台清理，完成后会显示真实删除条数。清理期间已不再召回这些记忆。'
            : '删除请求已被受理，但服务端仅返回了旧版软清除计数：原文可能仍在库中，详见下方说明。',
        });
        setCore(loadingSection<CoreMemoryListResponse>());
        setList(loadingSection<MemoryListResponse>());
        return result;
      },
      purgeStatus(signal) {
        return api.purgeStatus(signal);
      },
      reloadCore() {
        void loadCore();
      },
      reloadList() {
        void loadList();
        refreshObjects();
      },
    }),
    [loadCore, loadList, refreshObjects, sourceId],
  );

  const tombstoneId = forget.step === 'purging' ? forget.tombstoneId : null;
  const purgePollHandlerRef = useRef(handlers.purgeStatus);
  purgePollHandlerRef.current = handlers.purgeStatus;
  useEffect(() => {
    if (!tombstoneId) return undefined;
    let cancelled = false;
    const timer = setTimeout(() => {
      void pollForgetProgress({
        tombstoneId,
        handler: purgePollHandlerRef.current,
        intervalMs: PURGE_POLL_INTERVAL_MS,
        attempts: PURGE_POLL_MAX_ATTEMPTS,
        isCancelled: () => cancelled,
        onUpdate: (result) => {
          if (cancelled) return;
          if (result.decision === 'gone') {
            dispatchForget({ type: 'timeout' });
            return;
          }
          dispatchForget({ type: 'poll', decision: result.decision, item: result.item });
        },
      });
    }, PURGE_POLL_INTERVAL_MS);
    return () => {
      cancelled = true;
      clearTimeout(timer);
    };
  }, [tombstoneId]);

  if (sourceId) {
    // An older server might ignore memory_id. Never present the first unrelated row.
    const data = listQueryRef.current?.memoryId === sourceId ? list.data : null;
    const row = data?.memories.find(item => item.memory_id === sourceId &&
      (!item.record_type || item.record_type === 'memory'));
    const open = (id: string, withHistory = false) => {
      navigate(`/memory?tab=content&memory_id=${encodeURIComponent(id)}${withHistory ? '&history=1' : ''}`);
    };
    return (
      <div className="mem-content mem-source-reader">
        <div className="mem-source-reader__nav">
          <button type="button" className="ghost-button" onClick={() => navigate('/memory')}>← 返回星图</button>
          <button type="button" className="button button--small" onClick={() => navigate('/memory?tab=content')}>
            查看全部记忆
          </button>
        </div>
        {notice && <div className={`banner banner--${notice.tone}`} role="status">{notice.text}</div>}
        {list.status === 'error' ? (
          <SectionError title="记忆来源" resource="list" error={list.error} onRetry={loadList} />
        ) : !data ? <LoadingLines label="正在读取记忆" /> : row ? (
          <MemoryInspector
            key={sourceId} row={row} loaded={[row]} chartModel={null}
            backLabel="返回星图" headingRef={sourceHeading} handlers={handlers} objects={objects}
            onBack={() => navigate('/memory')}
            onSelect={open}
            onLoadHistoryAndSelect={id => open(id, true)}
            onSelectObject={id => navigate(`/memory?tab=content&object_id=${encodeURIComponent(id)}`)}
            onChanged={id => { if (id) open(id); }}
          />
        ) : <p role="status" className="panel">这条记忆已不可用。</p>}
      </div>
    );
  }

  return (
    <MemoryContentBody
      tab={tab}
      core={core}
      list={list.data && (list.data.limit !== limit || list.data.include !== include) ? loadingSection() : list}
      review={review}
      onReloadReview={reviewReload}
      include={include}
      flags={flags}
      onFlagsChange={setFlags}
      limit={limit}
      onLimitChange={setLimit}
      filters={filters}
      onFiltersChange={setFilters}
      forget={forget}
      onForgetAction={dispatchForget}
      handlers={handlers}
      notice={notice}
      onDismissNotice={() => setNotice(null)}
      source={source}
      onSourceChange={setSource}
      objectId={objectId}
      objects={objects}
      objectDirectoryStatus={objectDirectoryStatus}
      onRequestObjects={requestObjects}
      onRetryObjects={refreshObjects}
      onObjectChange={setObjectId}
      search={search}
      onSearchChange={setSearch}
      onLoadMore={() => void loadMore()}
      loadingMore={listBusy}
      importPanelOpen={importOpen}
      onToggleImport={importControl ? undefined : () => setImportOpen(!importOpen)}
      onCloseImport={() => setImportOpen(false)}
      defaultView={urlRawTab === 'list' ? 'list' : undefined}
    />
  );
}
