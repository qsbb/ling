/**
 * 记忆内容页（/memory）的回归测试。
 *
 * 这一页最容易出的两类错，测试都盯着：
 *
 * 1. **整页被一个错误盖住**。核心记忆 403 时列表必须照常显示，反之亦然——
 *    所以 `MemoryContentBody` 被单独渲染，用「核心失败 + 列表成功」证明互不传染。
 * 2. **假装能力存在**。没有分页、没有单条详情端点、没有后端 kind/时间筛选，
 *    所以测试同时断言界面**没有**「下一页」，且截断说明必须出现「没有分页」。
 *
 * 没有 DOM 测试库（仓库的取舍与 `dashboard.test.ts` / `about.test.ts` 一致）：
 * 用 `react-dom/server` 渲染受控组件做结构断言；交互（撤回、include=all、
 * forget 确认、375px）交给 `tests/e2e/memory_browser.mjs` 的真 Chromium。
 * 确认流程本身的状态迁移用纯 reducer 单测覆盖。
 */
import { createElement as h, type ReactNode } from 'react';
import { renderToStaticMarkup } from 'react-dom/server';
import { afterEach, describe, expect, it, vi } from 'vitest';
import {
  AWARENESS_TERM,
  DEFAULT_FILTERS,
  INITIAL_FORGET,
  MEMORY_POLICY_PUBLISHED_MESSAGE,
  MEMORY_POLICY_STATUS,
  MemoryContentBody,
  MemoryDangerZone,
  MemoryListSection,
  MemoryPage,
  MemorySettingsTab,
  PURGE_POLL_INTERVAL_MS,
  PURGE_POLL_MAX_ATTEMPTS,
  canRetryForget,
  canSubmitForget,
  confidenceLabel,
  decidePurgePoll,
  describePurgeCounts,
  forgetButtonLabel,
  coreOriginLabel,
  filterMemories,
  forgetReducer,
  formatAbsoluteTime,
  formatRelativeTime,
  includeMode,
  isForgetAccepted,
  isForgetPolling,
  kindLabel,
  pollForgetProgress,
  purgeCountsOf,
  memoryErrorCopy,
  memoryTabFromHref,
  memoryTabHref,
  originLabel,
  searchLoadedMemories,
  sortByCreatedDesc,
  type ForgetAcceptedResponse,
  type ForgetState,
  type MemoryHandlers,
  type PurgeStatusItem,
  type SectionState,
  type TombstoneFlags,
} from './components/MemoryPage';
import { CoreMemorySection } from './components/MemoryPage';
import { MemoryFocusLens } from './components/MemoryFocusLens';
import {
  buildMemoryMicroBeats,
  buildStarChartModel,
  connectedStarEntries,
  starAffinity,
  type StarChartModel,
} from './components/MemoryStarMap';
import { parseRoute, routePath } from './route';
import type {
  CoreMemoryItem,
  CoreMemoryListResponse,
  MemoryListResponse,
  MemoryRecord,
} from './types';

/* ------------------------------------------------------------------ 夹具 */

const MEM_A: MemoryRecord = {
  memory_id: 'mem_a',
  kind: 'assertion',
  text: '她住在杭州',
  origin: 'user_statement',
  visibility: 'subject_private',
  confidence: 0.8,
  retracted: false,
  retract_reason: null,
  supersedes: null,
  superseded_by: null,
  source_event_ids: ['turn:1'],
  valid_until: null,
  created_at: '2026-10-30T10:00:00+00:00',
  archived_at: null,
};

const MEM_B_TOMBSTONE: MemoryRecord = {
  ...MEM_A,
  memory_id: 'mem_b',
  text: '她搬到上海了',
  retracted: true,
  retract_reason: '地址过时',
  superseded_by: 'mem_c',
  created_at: '2026-10-01T10:00:00+00:00',
};

const MEM_C_ARCHIVED: MemoryRecord = {
  ...MEM_A,
  memory_id: 'mem_c',
  kind: 'episode',
  text: '去年冬天一起看过雪',
  origin: 'external_observation',
  created_at: '2025-12-01T10:00:00+00:00',
  archived_at: '2026-09-01T00:00:00+00:00',
};

function listResponse(rows: MemoryRecord[], overrides: Partial<MemoryListResponse> = {}): MemoryListResponse {
  return {
    memories: rows,
    limit: 50,
    total: rows.length,
    has_more: false,
    include: null,
    note: '默认只含未撤回且未归档的记忆',
    ...overrides,
  };
}

function ok<T>(data: T): SectionState<T> {
  return { status: 'ok', data, error: null };
}

const ACCEPTED: ForgetAcceptedResponse = {
  tombstone_id: 'purge_1',
  generation: 2,
  events_cancelled: 3,
  state: 'pending',
};

function purgeItem(patch: Partial<PurgeStatusItem> = {}): PurgeStatusItem {
  return {
    tombstone_id: 'purge_1',
    state: 'pending',
    requested_at: '2026-11-09T05:00:00+00:00',
    completed_at: null,
    memories_deleted: 0,
    episodes_deleted: 0,
    core_deleted: 0,
    awareness_deleted: 0,
    embeddings_deleted: 0,
    entities_deleted: 0,
    retrieval_logs_deleted: 0,
    events_cancelled: 3,
    events_scrubbed: 0,
    error_code: null,
    ...patch,
  };
}

const DONE_ITEM = purgeItem({
  state: 'done',
  completed_at: '2026-11-09T05:00:07+00:00',
  memories_deleted: 43,
  episodes_deleted: 7,
  core_deleted: 2,
  awareness_deleted: 1,
  embeddings_deleted: 43,
  entities_deleted: 12,
  retrieval_logs_deleted: 5,
});

const FAILED_ITEM = purgeItem({ state: 'failed', error_code: 'OperationalError' });

/** 把状态机推进到指定步骤，避免每个用例重写一长串 reducer 调用。 */
function toStep(target: 'purging' | 'done' | 'failed' | 'timeout'): ForgetState {
  let state = forgetReducer(INITIAL_FORGET, { type: 'begin' });
  state = forgetReducer(state, { type: 'ack', value: true });
  state = forgetReducer(state, { type: 'submit' });
  state = forgetReducer(state, { type: 'accepted', accepted: ACCEPTED });
  if (target === 'purging') return state;
  if (target === 'done') return forgetReducer(state, { type: 'poll', decision: 'done', item: DONE_ITEM });
  if (target === 'failed') return forgetReducer(state, { type: 'poll', decision: 'failed', item: FAILED_ITEM });
  return forgetReducer(state, { type: 'timeout' });
}

const HANDLERS: MemoryHandlers = {
  forgetSource: async () => {},
  readSource: async () => ({ text: "", created_at: "" }),
  annotateObject: async () => undefined,
  retract: async () => undefined,
  supersede: async () => undefined,
  saveCore: async () => undefined,
  deleteCore: async () => undefined,
  forget: async () => ACCEPTED,
  purgeStatus: async () => ({ items: [] }),
  reloadCore: () => undefined,
  reloadList: () => undefined,
};

const FLAGS_OFF: TombstoneFlags = { retracted: false, archived: false };

function renderList(
  props: Partial<Parameters<typeof MemoryListSection>[0]> & {
    state?: SectionState<MemoryListResponse>;
  } = {},
): string {
  const state = props.state ?? ok(listResponse([MEM_A]));
  return renderToStaticMarkup(
    h(MemoryListSection, {
      state,
      include: props.include ?? null,
      flags: props.flags ?? FLAGS_OFF,
      onFlagsChange: props.onFlagsChange ?? (() => undefined),
      limit: props.limit ?? 50,
      onLimitChange: props.onLimitChange ?? (() => undefined),
      filters: props.filters ?? DEFAULT_FILTERS,
      onFiltersChange: props.onFiltersChange ?? (() => undefined),
      handlers: props.handlers ?? HANDLERS,
      onReload: props.onReload ?? (() => undefined),
      source: props.source ?? null,
      onSourceChange: props.onSourceChange ?? (() => undefined),
      objectId: props.objectId ?? null,
      objects: props.objects ?? [],
      onObjectChange: props.onObjectChange ?? (() => undefined),
      search: props.search ?? '',
      onSearchChange: props.onSearchChange ?? (() => undefined),
      onLoadMore: props.onLoadMore ?? (() => undefined),
      loadingMore: props.loadingMore ?? false,
      defaultView: props.defaultView ?? 'list',
    }),
  );
}

function renderBody(
  core: SectionState<CoreMemoryListResponse>,
  list: SectionState<MemoryListResponse>,
  overrides: Partial<Parameters<typeof MemoryContentBody>[0]> = {},
): string {
  return renderToStaticMarkup(
    h(MemoryContentBody, {
      core,
      list,
      include: overrides.include ?? null,
      flags: overrides.flags ?? FLAGS_OFF,
      onFlagsChange: overrides.onFlagsChange ?? (() => undefined),
      limit: overrides.limit ?? 50,
      onLimitChange: overrides.onLimitChange ?? (() => undefined),
      filters: overrides.filters ?? DEFAULT_FILTERS,
      onFiltersChange: overrides.onFiltersChange ?? (() => undefined),
      forget: overrides.forget ?? INITIAL_FORGET,
      onForgetAction: overrides.onForgetAction ?? (() => undefined),
      handlers: overrides.handlers ?? HANDLERS,
      notice: overrides.notice ?? null,
      onDismissNotice: overrides.onDismissNotice ?? (() => undefined),
    }),
  );
}

const CORE_ITEM: CoreMemoryItem = {
  core_id: 'core_1',
  label: '称呼',
  text: '叫我小林',
  priority: 10,
  scope: 'private',
  origin_kind: 'manual',
  created_at: '2026-10-01T09:00:00+00:00',
  updated_at: '2026-10-20T09:00:00+00:00',
};

function coreResponse(items: CoreMemoryItem[], limit = 20): CoreMemoryListResponse {
  return { items, limit, note: '核心记忆每轮注入' };
}

function renderDanger(state: ForgetState): string {
  return renderToStaticMarkup(
    h(MemoryDangerZone, {
      state,
      dispatch: () => undefined,
      handlers: HANDLERS,
    }),
  );
}

function withNode(markup: ReactNode): string {
  return renderToStaticMarkup(h('div', null, markup));
}

/* ------------------------------------------------------------------ 路由 */

describe('记忆页路由（/memory）', () => {
  it('/memory 解析成 memory 路由，routePath 生成 /memory', () => {
    expect(parseRoute('/memory')).toEqual({ name: 'memory' });
    expect(parseRoute('/memory/')).toEqual({ name: 'memory' });
    expect(routePath({ name: 'memory' })).toBe('/memory');
  });

  it('旧路径 /settings/memory 现在是指向 /memory?tab=settings 的重定向', () => {
    // Step 4 之前它解析成 memory（一页内容）；现在它是重定向表的精确条目，
    // 由壳层 replace 到带 tab 的新地址。`memoryTabFromHref` 仍认它，
    // 所以首帧开的 tab 与 replace 之后一致（不会先开错再跳一次）。
    expect(parseRoute('/settings/memory')).toEqual({
      name: 'legacyRedirect',
      to: '/memory?tab=settings',
    });
  });

  it('tab 深链来自 query；旧路径默认开调参 tab', () => {
    expect(memoryTabFromHref('/memory')).toBe('graph');
    expect(memoryTabFromHref('/memory?tab=settings')).toBe('settings');
    expect(memoryTabFromHref('/memory?tab=settings&x=1')).toBe('settings');
    // 不认识的 tab 值不猜，回到内容 tab
    expect(memoryTabFromHref('/memory?tab=whatever')).toBe('graph');
    // 旧书签：/settings/memory 打开的是「记忆与学习」调参页
    expect(memoryTabFromHref('/settings/memory')).toBe('settings');
  });

  it('tab 链接是可深链的路径，而不是 hash', () => {
    expect(memoryTabHref('content')).toBe('/memory?tab=content');
    expect(memoryTabHref('settings')).toBe('/memory?tab=settings');
    expect(memoryTabHref('settings')).not.toContain('#');
  });
});

/* ------------------------------------------------------------------ 渲染 */

describe('记忆页整体渲染', () => {
  const html = renderToStaticMarkup(h(MemoryPage, {}));

  it('四个分区都有深链，初始只选中记忆库', () => {
    for (const [tab, label] of [
      ['graph', '记忆库'], ['review', '夜间回顾'], ['conflicts', '冲突确认'], ['debug', '召回透视'], ['settings', '设置与隐私'],
    ] as const) {
      expect(html).toContain(`href="${memoryTabHref(tab)}"`);
      expect(html).toContain(`data-testid="mem-tab-${tab}">${label}</a>`);
      expect(memoryTabFromHref(memoryTabHref(tab))).toBe(tab);
    }
    expect(html.match(/aria-current="location"/g) ?? []).toHaveLength(1);
    expect(html).not.toContain('aria-current="page"'); // 页面级当前项由应用主导航管理。
  });

  it('首屏可以搜索本批、没有假分页', () => {
    expect(html).toContain('正在读取记忆列表');
    // 搜索走服务端（`q`），所以文案不再限定「已加载的」——它能找到第一页之外的旧条目。
    expect(html).toContain('搜索记忆库');
    expect(html).not.toContain('搜索已加载的记忆');
    expect(html).not.toContain('下一页');
    expect(html).not.toContain('上一页');
    expect(html).not.toContain('page=2');
  });
});

/* ------------------------------------------------------------------ 核心记忆 */

describe('核心记忆分段', () => {
  it('空态说明还没有核心记忆，并给出可照抄的例子', () => {
    const html = renderToStaticMarkup(
      h(CoreMemorySection, { state: ok(coreResponse([])), handlers: HANDLERS, onReload: () => undefined }),
    );
    expect(html).toContain('data-testid="mem-core-empty"');
    expect(html).toContain('还没有核心记忆');
    expect(html).toContain('叫我小林');
  });

  it('失败态显示原因与重试，且说明不影响其它分段', () => {
    const html = renderToStaticMarkup(
      h(CoreMemorySection, {
        state: {
          status: 'error',
          data: null,
          error: {
            reason: '服务端内部错误',
            hint: '可以重试',
            retriable: true,
            code: 'internal',
            detail: null,
            traceId: 'tr_x',
          },
        },
        handlers: HANDLERS,
        onReload: () => undefined,
      }),
    );
    expect(html).toContain('核心记忆读不到：服务端内部错误');
    expect(html).toContain('这一块失败不影响页面其它分段');
    expect(html).toContain('trace：tr_x');
    expect(html).toMatch(/<button[^>]*>.*重试<\/button>/);
    expect(html).not.toContain('还没有核心记忆');
  });

  it('403 按账号粒度写，不出现「该会话」；且不给重试按钮（重试无用）', () => {
    const html = renderToStaticMarkup(
      h(CoreMemorySection, {
        state: {
          status: 'error',
          data: null,
          error: {
            reason: '没有权限访问该会话',
            hint: '',
            retriable: false,
            code: 'forbidden',
            detail: null,
            traceId: 'tr_403',
          },
        },
        handlers: HANDLERS,
        onReload: () => undefined,
      }),
    );
    expect(html).toContain('核心记忆读不到：当前账号没有访问权限');
    // 核心记忆是账号级资源：不能说成「该会话」，也不能让人以为换会话能读
    expect(html).not.toContain('该会话');
    expect(html).toContain('账号级资源');
    expect(html).toContain('不按会话分');
    expect(html).toContain('data-testid="mem-section-no-retry"');
    expect(html).toContain('重试不会有不同结果');
    expect(html).toContain('data-retriable="false"');
    // 无权限时不给可点的重试入口（403 重试无用）
    expect(html).not.toMatch(/<button[^>]*>.*重试<\/button>/);
    // 只有账号闸那一类原因才给改密入口；普通 403 不放「点了没用」的链接
    expect(html).not.toContain('href="/settings/account"');
    expect(html).toContain('trace：tr_403');
  });

  it('403 若带 must_change_password，给出可执行的指路，且不承诺自动恢复', () => {
    const html = renderToStaticMarkup(
      h(CoreMemorySection, {
        state: {
          status: 'error',
          data: null,
          error: {
            reason: '没有权限访问该会话',
            hint: '',
            retriable: false,
            code: 'forbidden',
            detail: 'must_change_password',
            traceId: null,
          },
        },
        handlers: HANDLERS,
        onReload: () => undefined,
      }),
    );
    expect(html).toContain('当前账号没有访问权限');
    expect(html).toContain('首次登录还没改初始口令');
    // 改密入口是真链接（route.ts 里既有 /settings/account），不是「账号页」纯文本
    expect(html).toContain('href="/settings/account"');
    expect(html).toContain('设置 → 账号');
    expect(html).not.toContain('账号页');
    expect(html).toContain('重新进入本页');
    // 2026-11 验收实测：停在 403 的 4 秒内 `/v1/memory`、`/v1/core-memory` 请求数为 0，
    // 也没有 focus / visibilitychange 重新取数。这句不实陈述不许再写回来。
    expect(html).not.toContain('本页会自动恢复');
    expect(html).not.toContain('该会话');
  });

  it('读取失败时不开放核心记忆写入', () => {
    const html = renderToStaticMarkup(h(CoreMemorySection, {
      state: { status: 'error', data: null, error: null },
      handlers: HANDLERS,
      onReload: () => undefined,
    }));
    expect(html).toContain('核心记忆读不到');
    expect(html).not.toContain('添加条目');
    expect(html).not.toContain('data-testid="mem-core-form"');
  });

  it('注入说明写清例外：群聊过滤 / 800 字符预算 / 完全隔离模式', () => {
    const html = renderToStaticMarkup(
      h(CoreMemorySection, { state: ok(coreResponse([CORE_ITEM])), handlers: HANDLERS, onReload: () => undefined }),
    );
    expect(html).toContain('不保证全部注入');
    expect(html).toContain('群聊里只注入作用域为「群聊 / 全局」的条目');
    expect(html).toContain('800 字符');
    expect(html).toContain('按优先级截断');
    expect(html).toContain('完全隔离');
    // 旧的绝对化口径不能再出现（实际群聊会过滤、超预算会截断）
    expect(html).not.toContain('每一轮对话都会注入');
  });

  it('列表里显示 label / 内容 / 优先级 / 作用域与两个时间', () => {
    const html = renderToStaticMarkup(
      h(CoreMemorySection, {
        state: ok(coreResponse([CORE_ITEM])),
        handlers: HANDLERS,
        onReload: () => undefined,
      }),
    );
    expect(html).toContain('称呼');
    expect(html).toContain('叫我小林');
    expect(html).toContain('优先级 10');
    expect(html).toContain('私聊');
    expect(html).toContain('来源 手动写入');
    expect(html).toContain(formatAbsoluteTime(CORE_ITEM.created_at));
    expect(html).toContain(formatAbsoluteTime(CORE_ITEM.updated_at));
    expect(html).toContain('1 / 20 条');
  });

  it('满 20 条时新增被禁用并说明原因（覆盖已有 label 仍可用）', () => {
    const items = Array.from({ length: 20 }, (_, index) => ({
      ...CORE_ITEM,
      core_id: `core_${index}`,
      label: `label_${index}`,
    }));
    const html = renderToStaticMarkup(
      h(CoreMemorySection, { state: ok(coreResponse(items)), handlers: HANDLERS, onReload: () => undefined }),
    );
    expect(html).toContain('已达 20 条上限');
    expect(html).toMatch(/<button[^>]*disabled[^>]*>添加条目<\/button>/);
    expect(html).toContain('20 / 20 条');
    expect(html).toContain('编辑');
    expect(html).not.toContain('data-testid="mem-core-form"');
  });

  it('删除是软删除，二次确认里写清「没有恢复入口」', () => {
    // 确认面板只在点「停用…」后出现；这里用 SSR 无法点，改由 markdown/E2E 覆盖，
    // 本用例先锁住「删除入口文案不冒充硬删除」。
    const html = renderToStaticMarkup(
      h(CoreMemorySection, { state: ok(coreResponse([CORE_ITEM])), handlers: HANDLERS, onReload: () => undefined }),
    );
    expect(html).toContain('删除是软删除');
    expect(html).toContain('没有恢复入口');
    expect(html).toContain('停用…');
  });
});

/* ------------------------------------------------------------------ 列表状态 */

describe('记忆列表：空态 / 失败 / 截断', () => {
  it('默认口径的空态提示墓碑默认不显示', () => {
    const html = renderList({ state: ok(listResponse([])), include: null });
    expect(html).toContain('data-testid="mem-list-empty"');
    expect(html).toContain('没有现行记忆');
    expect(html).toContain('默认不含已撤回或已归档的条目');
  });

  it('include=all 的空态不说「可能被撤回」，因为已经取回墓碑了', () => {
    const html = renderList({
      state: ok(listResponse([], { include: 'all' })),
      include: 'all',
      flags: { retracted: true, archived: true },
    });
    expect(html).toContain('当前范围内没有条目');
    expect(html).not.toContain('可能是条目被撤回或归档了');
  });

  it('搜索无结果与「库里本来就空」是两个空态，不能共用一句「没有现行记忆」', () => {
    const searched = renderList({
      state: ok(listResponse([], { offset: 0, total: 0 })),
      search: '纸风车',
    });
    expect(searched).toContain('data-testid="mem-search-empty"');
    expect(searched).toContain('没有匹配「纸风车」的记忆');
    // 反向：不能把"这一个词没命中"说成"整个记忆库没有记忆"。
    expect(searched).not.toContain('没有现行记忆');
    expect(searched).not.toContain('data-testid="mem-list-empty"');

    const empty = renderList({ state: ok(listResponse([])), search: '' });
    expect(empty).toContain('data-testid="mem-list-empty"');
    expect(empty).toContain('没有现行记忆');
    expect(empty).not.toContain('data-testid="mem-search-empty"');
  });

  it('清理进行中按 extraction.state=purging 说明状态，而不是「没有匹配」', () => {
    const html = renderList({
      state: ok(listResponse([], {
        offset: 0, total: 0,
        extraction: { state: 'purging', at: '2026-11-09T05:00:00+00:00' },
      })),
      search: '散步',
    });
    expect(html).toContain('记忆正在清理，清理完成后才能查看');
    // 标题也必须说"正在清理"，不能反过来告诉用户"没有现行记忆"。
    expect(html).toContain('<strong>记忆正在清理</strong>');
    expect(html).not.toContain('没有现行记忆');
  });

  it('清理中的普通空态也不说「没有现行记忆」', () => {
    const html = renderList({
      state: ok(listResponse([], { extraction: { state: 'purging', at: null } })),
      search: '',
    });
    expect(html).toContain('<strong>记忆正在清理</strong>');
    expect(html).toContain('记忆正在清理。');
    expect(html).not.toContain('没有现行记忆');
  });

  it('搜索有命中时，计数同时给出「匹配总数」与「已取回」，不只说已加载', () => {
    const html = renderList({
      state: ok(listResponse([MEM_A], { offset: 0, total: 137, has_more: true })),
      search: '杭州',
    });
    expect(html).toContain('匹配 137 条');
    expect(html).toContain('已取回 1 条');
    expect(html).toContain('还有 136 条未取回');
    expect(html).not.toContain('搜索仅限本批');
  });

  it('有搜索词时就提供真实的翻页入口（服务端接受带 q 的 offset）', () => {
    const html = renderList({
      state: ok(listResponse([MEM_A], { offset: 0, total: 137, has_more: true })),
      search: '杭州',
    });
    expect(html).toContain('data-testid="mem-load-more"');
    expect(html).toContain('加载更早的记忆');
  });

  it('搜索命中全被本地筛选挡住时，说清命中在哪、别让人以为没搜到', () => {
    const html = renderList({
      state: ok(listResponse([MEM_C_ARCHIVED], { offset: 0, total: 3 })),
      search: '雪',
      filters: { kind: 'assertion', range: 'all' },
    });
    expect(html).toContain('data-testid="mem-filter-empty"');
    expect(html).toContain('匹配「雪」的 3 条都落在当前筛选之外');
    expect(html).not.toContain('data-testid="mem-search-empty"');
  });

  it('失败态显示原因、重试与作用范围，不显示空态文案', () => {
    const html = renderList({
      state: {
        status: 'error',
        data: null,
        error: {
          reason: '服务端内部错误',
          hint: '可以重试',
          retriable: true,
          code: 'internal',
          detail: null,
          traceId: null,
        },
      },
    });
    expect(html).toContain('记忆列表读不到：服务端内部错误');
    expect(html).toContain('重试');
    expect(html).toContain('这一块失败不影响页面其它分段');
    expect(html).not.toContain('没有现行记忆');
  });

  it('列表分段遇到账号闸 403 时，也给同一个可点的改密入口', () => {
    const html = renderList({
      state: {
        status: 'error',
        data: null,
        error: {
          reason: '没有权限访问该会话',
          hint: '',
          retriable: false,
          code: 'forbidden',
          detail: 'must_change_password',
          traceId: null,
        },
      },
    });
    expect(html).toContain('记忆列表读不到：当前账号没有访问权限');
    expect(html).toContain('href="/settings/account"');
    expect(html).toContain('设置 → 账号');
    expect(html).not.toContain('本页会自动恢复');
  });

  it('has_more 时明说没有分页、最多 200 条，不画假翻页', () => {
    const data = listResponse([MEM_A], { total: 260, has_more: true, limit: 200 });
    const html = renderList({ state: ok(data), limit: 200 });
    expect(html).toContain('data-testid="mem-limit-notice"');
    expect(html).toContain('还有 259 条未取回');
    expect(html).toContain('接口单次最多返回 200 条');
    // 没有搜索词时翻页仍不可用（服务端只在有 `q` 或 `source` 时接受 `offset`），
    // 但入口改成"去搜索"，而不是把这条路彻底堵死。
    expect(html).not.toContain('加载最近 200 条');
    expect(html).toContain('输入搜索词可以继续往更早的记录里找');
    expect(html).not.toContain('data-testid="mem-load-more"');
    expect(html).not.toContain('下一页');
  });

  it('墓碑开关映射到契约的 include（两开关 → all）', () => {
    expect(includeMode({ retracted: false, archived: false })).toBeNull();
    expect(includeMode({ retracted: true, archived: false })).toBe('retracted');
    expect(includeMode({ retracted: false, archived: true })).toBe('archived');
    expect(includeMode({ retracted: true, archived: true })).toBe('all');
  });

  it('批次没取全且还能扩大时，提供真实的 200 条加载入口', () => {
    const html = renderList({ state: ok(listResponse([MEM_A], { total: 80, has_more: true })) });
    expect(html).toContain('还有 79 条未取回');
    // 有搜索词之后才能继续往后翻；没有搜索词时给的是「先扩大这一批」。
    expect(html).toContain('加载最近 200 条');
    expect(html).not.toContain('搜索仅限本批');
  });

  it('历史筛选按原有两个独立开关展示', () => {
    const html = renderList({ include: 'retracted', flags: { retracted: true, archived: false } });
    expect(html).toContain('显示已撤回');
    expect(html).toContain('显示已归档');
    expect(html).toContain('同时加载历史条目');
    expect(html).toContain('包含历史');
  });
});

/* ------------------------------------------------------------------ 列表行 */

describe('记忆列表行：时间 / 来源 / 置信度 / 墓碑标记', () => {
  it('显示绝对时间（相对时间只是括号里的辅助）', () => {
    const html = renderList({ state: ok(listResponse([MEM_A])) });
    expect(html).toContain(formatAbsoluteTime(MEM_A.created_at));
    expect(html).toContain('记下时间');
    expect(html).toMatch(/\d+ (分钟|小时|天|个月|年)前|刚刚/);
  });

  it('显示 origin 中文与置信度百分比', () => {
    const html = renderList({ state: ok(listResponse([MEM_A])) });
    expect(html).toContain('你说的');
    expect(html).toContain('置信度 80%');
  });

  it('已撤回的墓碑标出状态与理由，且没有撤回/纠正按钮（只读）', () => {
    const html = renderList({
      state: ok(listResponse([MEM_B_TOMBSTONE])),
      include: 'retracted',
      flags: { retracted: true, archived: false },
    });
    expect(html).toContain('撤回理由：地址过时');
    expect(html).toContain('历史记录 · 只读');
    expect(html).not.toContain('撤回…');
    expect(html).not.toContain('纠正…');
  });

  it('被纠正的旧条目标「已被纠正」并给出新条目 id', () => {
    const html = renderList({
      state: ok(listResponse([MEM_B_TOMBSTONE])),
      include: 'all',
      flags: { retracted: true, archived: true },
    });
    expect(html).toContain('已被纠正');
    expect(html).toContain('纠正后的条目');
    expect(html).toContain('mem_c');
  });

  it('已归档条目标「已归档」，并保留归档时间', () => {
    const html = renderList({
      state: ok(listResponse([MEM_C_ARCHIVED])),
      include: 'archived',
      flags: { retracted: false, archived: true },
    });
    expect(html).toContain('已归档');
    expect(html).toContain(formatAbsoluteTime(MEM_C_ARCHIVED.archived_at));
  });

  it('模型推测单独标「推测，不是事实」', () => {
    const inferred = { ...MEM_A, origin: 'model_inference' };
    const html = renderList({ state: ok(listResponse([inferred])) });
    expect(html).toContain('推测，不是事实');
    expect(html).toContain('模型推测');
  });

  it('详情只使用批次数据，呈现编号、可见范围和来源事件', () => {
    const html = renderList({ state: ok(listResponse([MEM_A])) });
    expect(html).toContain('记忆详情');
    expect(html).toContain('记录编号与来源事件');
    expect(html).toContain('mem_a');
    expect(html).toContain('仅本人');
    expect(html).toContain('turn:1');
  });

  it('同一时间轴按记下时间排列，不按类型重排', () => {
    const rows = [
      { ...MEM_A, memory_id: 'p', kind: 'procedure', created_at: '2026-06-04T00:00:00Z', text: '先看日程再看记忆' },
      { ...MEM_A, memory_id: 'e', kind: 'episode', created_at: '2026-10-04T00:00:00Z', text: '昨天去了湖边' },
      { ...MEM_A, memory_id: 'x', kind: 'mystery', created_at: '2026-09-04T00:00:00Z', text: '神秘类型' },
    ];
    const html = renderList({ state: ok(listResponse(rows)) });
    expect(html.indexOf('昨天去了湖边')).toBeLessThan(html.indexOf('神秘类型'));
    expect(html.indexOf('神秘类型')).toBeLessThan(html.indexOf('先看日程再看记忆'));
    expect(html).toContain('mystery');
  });

  it('时间倒序（服务端已排序，前端也不漂）', () => {
    const rows = [
      { ...MEM_A, memory_id: 'old', created_at: '2026-01-01T00:00:00+00:00' },
      { ...MEM_A, memory_id: 'new', created_at: '2026-10-30T10:00:00+00:00' },
    ];
    expect(sortByCreatedDesc(rows).map((row) => row.memory_id)).toEqual(['new', 'old']);
  });
});

/* ------------------------------------------------------------------ 筛选 */

describe('前端筛选（kind / 时间）', () => {
  const now = new Date('2026-11-01T00:00:00Z');

  it('kind 过滤只保留对应类型', () => {
    const rows = [MEM_A, MEM_C_ARCHIVED];
    expect(filterMemories(rows, { kind: 'episode', range: 'all' }, now)).toEqual([MEM_C_ARCHIVED]);
  });

  it('时间范围过滤按 created_at，范围外的不显示', () => {
    const rows = [MEM_A, MEM_C_ARCHIVED];
    expect(filterMemories(rows, { kind: 'all', range: '30d' }, now)).toEqual([MEM_A]);
  });

  it('created_at 为空的旧数据不在时间范围里冒充', () => {
    const noTime = { ...MEM_A, memory_id: 'no_time', created_at: null };
    expect(filterMemories([noTime], { kind: 'all', range: '7d' }, now)).toEqual([]);
    expect(filterMemories([noTime], { kind: 'all', range: 'all' }, now)).toEqual([noTime]);
  });

  it('按对象看显示活动对象、对象计数与清除入口', () => {
    const html = renderList({
      objectId: 'ent_group_1',
      objects: [
        { entity_id: 'self', name: '她自己', kind: 'self', aliases: [], count: 2 },
        { entity_id: 'ent_group_1', name: '群 300400500', kind: 'group', aliases: [], count: 1 },
      ],
    });
    expect(html).toContain('data-testid="mem-object-active"');
    expect(html).toContain('按对象看 · 群 300400500');
    expect(html).toContain('群 300400500 · 1 条');
    expect(html).toContain('清除');
  });

  it('会话筛选把群聊和私聊分开，群聊不冒充仅本人', () => {
    const group = {
      ...MEM_A,
      memory_id: 'mem_group',
      visibility: 'group_scope' as const,
      import_source: {
        source: 'astrbot_memory_companion', record_id: 'g1', memory_type: 'conversation_summary',
        platform: 'aiocqhttp', session_id: 'default:GroupMessage:100200300', bot_qq: '10000',
        owner_qq: '10001', occurred_at: null, created_at: MEM_A.created_at ?? '',
        updated_at: MEM_A.created_at ?? '', valid_from: null, valid_to: null,
      },
    };
    const privateRow = { ...MEM_A, memory_id: 'mem_private' };
    const rows = [group, privateRow];
    expect(filterMemories(rows, { kind: 'all', range: 'all', originScope: 'group' }, now).map((r) => r.memory_id)).toEqual(['mem_group']);
    expect(filterMemories(rows, { kind: 'all', range: 'all', originScope: 'private' }, now).map((r) => r.memory_id)).toEqual(['mem_private']);
    expect(filterMemories(rows, { kind: 'all', range: 'all' }, now).map((r) => r.memory_id)).toEqual(['mem_group', 'mem_private']);
  });

  it('筛选只作用于已取回的数据：界面明说已取回 X 条 / 筛选后 Y 条', () => {
    const html = renderList({ state: ok(listResponse([MEM_A, MEM_C_ARCHIVED])) });
    expect(html).toContain('搜索记忆库');
    expect(html).toContain('已加载 2 条');
  });

  it('筛选后为空时给专门的空态，而不是说「没有记忆」', () => {
    const html = renderList({
      state: ok(listResponse([MEM_C_ARCHIVED])),
      filters: { kind: 'assertion', range: 'all' },
    });
    expect(html).toContain('data-testid="mem-filter-empty"');
    expect(html).toContain('这批记忆里没有匹配项');
  });
});

/* ------------------------------------------------------------------ 部分失败 */

describe('部分失败：一块失败不盖住整页', () => {
  it('核心记忆 403、列表成功时，列表内容照常渲染', () => {
    const html = renderBody(
      {
        status: 'error',
        data: null,
        error: {
          reason: '没有权限访问该会话',
          hint: '',
          retriable: false,
          code: 'forbidden',
          detail: null,
          traceId: null,
        },
      },
      ok(listResponse([MEM_A])),
    );
    // 核心分段：错误可见，且按账号粒度写（不是「该会话」）
    expect(html).toContain('核心记忆读不到：当前账号没有访问权限');
    expect(html).not.toContain('该会话');
    // 列表分段：真实内容可见，没有被整页错误吞掉
    expect(html).toContain('她住在杭州');
    expect(html).toContain('data-testid="mem-list"');
    // 没有整页级错误面板（dash-error 是整页失败的样子）
    expect(html).not.toContain('dash-error');
  });

  it('列表失败、核心记忆成功时，核心记忆照常渲染', () => {
    const html = renderBody(
      ok(coreResponse([CORE_ITEM])),
      {
        status: 'error',
        data: null,
        error: {
          reason: '服务端内部错误',
          hint: '',
          retriable: true,
          code: 'internal',
          detail: null,
          traceId: null,
        },
      },
    );
    expect(html).toContain('记忆列表读不到：服务端内部错误');
    expect(html).toContain('叫我小林');
    expect(html).not.toContain('dash-error');
  });

  it('两个分段都失败时仍是两条独立错误，不是一句「加载失败」', () => {
    const failure = {
      status: 'error' as const,
      data: null,
      error: {
        reason: '网络断了',
        hint: '确认后端可用',
        retriable: true,
        code: 'network_error',
        detail: null,
        traceId: null,
      },
    };
    const html = renderBody(failure, { ...failure });
    expect(html).toContain('核心记忆读不到：无法连接服务端');
    expect(html).toContain('记忆列表读不到：无法连接服务端');
    expect((html.match(/data-testid="mem-section-error"/g) ?? []).length).toBe(2);
    // 网络失败可重试：两个分段各自给出重试按钮
    expect((html.match(/<button[^>]*>.*?重试<\/button>/g) ?? []).length).toBe(2);
  });

  it('三类失败可区分：403 无权限（重试无用）/ 500 可重试 / 网络失败可重试', () => {
    const section = (code: string, retriable: boolean, detail: string | null = null) => ({
      status: 'error' as const,
      data: null,
      error: {
        reason: '没有权限访问该会话',
        hint: '通用提示',
        retriable,
        code,
        detail,
        traceId: null,
      },
    });

    const forbidden = renderBody(section('forbidden', false), ok(listResponse([MEM_A])));
    const internal = renderBody(section('internal', true), ok(listResponse([MEM_A])));
    const offline = renderBody(section('network_error', true), ok(listResponse([MEM_A])));

    // 403：账号级、重试无用、没有重试按钮
    expect(forbidden).toContain('核心记忆读不到：当前账号没有访问权限');
    expect(forbidden).toContain('重试不会有不同结果');
    expect(forbidden).not.toContain('可以重试');
    expect(forbidden).not.toContain('服务端内部错误');
    expect(forbidden).not.toMatch(/<button[^>]*>.*?重试<\/button>/);

    // 500：可重试，且绝不能被说成权限问题
    expect(internal).toContain('核心记忆读不到：服务端内部错误');
    expect(internal).toContain('不是权限问题');
    expect(internal).toContain('可以直接重试');
    expect(internal).not.toContain('没有访问权限');
    expect(internal).not.toContain('该会话');
    expect(internal).toMatch(/<button[^>]*>.*?重试<\/button>/);

    // 网络失败：可重试，也不同于权限问题
    expect(offline).toContain('核心记忆读不到：无法连接服务端');
    expect(offline).toContain('请求没有到达后端');
    expect(offline).toMatch(/<button[^>]*>.*?重试<\/button>/);

    // 三条原因必须互不相同（不许一句「加载失败」糊过去）
    const reasons = [forbidden, internal, offline].map(
      (markup) => markup.match(/核心记忆读不到：([^<]+)/)?.[1] ?? '',
    );
    expect(new Set(reasons).size).toBe(3);
  });

  it('业务错误原样透出，不替服务端编原因', () => {
    const html = renderBody(
      ok(coreResponse([CORE_ITEM])),
      {
        status: 'error',
        data: null,
        error: {
          reason: 'limit 必须在 1..200 之间',
          hint: '',
          retriable: false,
          code: 'invalid_request',
          detail: null,
          traceId: null,
        },
      },
    );
    expect(html).toContain('记忆列表读不到：limit 必须在 1..200 之间');
    // 不可重试的请求错误同样不该出现重试按钮
    expect(html).not.toMatch(/<button[^>]*>.*?重试<\/button>/);
  });
});

/* ------------------------------------------------------------------ 错误文案 */

describe('错误文案：按资源粒度 + 可操作性', () => {
  const forbidden = {
    reason: '没有权限访问该会话',
    hint: '',
    retriable: false,
    code: 'forbidden',
    detail: null,
    traceId: null,
  };

  it('403 是账号级资源，不说「该会话」，也不给重试', () => {
    const core = memoryErrorCopy('core', forbidden);
    expect(core.reason).toBe('当前账号没有访问权限');
    expect(core.hint).toContain('核心记忆是账号级资源');
    expect(core.hint).not.toContain('该会话');
    expect(core.retryable).toBe(false);

    const list = memoryErrorCopy('list', forbidden);
    expect(list.reason).toBe('当前账号没有访问权限');
    expect(list.hint).toContain('记忆列表是账号级资源');
    expect(list.hint).not.toContain('该会话');
    expect(list.retryable).toBe(false);
  });

  it('403 + detail=must_change_password 指向真实原因（账号闸），并给出可执行步骤', () => {
    const copy = memoryErrorCopy('core', { ...forbidden, detail: 'must_change_password' });
    expect(copy.hint).toContain('首次登录还没改初始口令');
    expect(copy.hint).toContain('设置 → 账号');
    expect(copy.hint).toContain('重新进入本页');
    // 页面不会自动恢复：不要写回「本页会自动恢复」
    expect(copy.hint).not.toContain('本页会自动恢复');
    expect(copy.retryable).toBe(false);
  });

  it('500 可重试、明说不是权限问题；网络失败可重试', () => {
    const internal = memoryErrorCopy('core', {
      reason: '服务端内部错误',
      hint: '可以重试；持续失败请查看服务端日志。',
      retriable: true,
      code: 'internal',
      detail: null,
      traceId: null,
    });
    expect(internal.reason).toBe('服务端内部错误');
    expect(internal.hint).toContain('不是权限问题');
    expect(internal.retryable).toBe(true);

    const offline = memoryErrorCopy('list', {
      reason: '无法连接服务端',
      hint: '',
      retriable: true,
      code: 'network_error',
      detail: null,
      traceId: null,
    });
    expect(offline.reason).toBe('无法连接服务端');
    expect(offline.hint).toContain('请求没有到达后端');
    expect(offline.retryable).toBe(true);
  });

  it('没有错误对象时不编原因', () => {
    expect(memoryErrorCopy('core', null).reason).toBe('请求失败');
  });
});

/* ------------------------------------------------------------------ 危险操作 */

describe('危险操作：遗忘全部的二次确认流', () => {
  it('初始只能点「遗忘全部记忆…」，且明说无法撤销', () => {
    const html = renderDanger(INITIAL_FORGET);
    expect(html).toContain('危险操作');
    expect(html).toContain('无法撤销');
    expect(html).toContain('遗忘全部记忆…');
    // 首屏明说是真删，且四类记忆 + 派生数据都点到
    expect(html).toContain('从数据库里真正删除');
    expect(html).not.toContain('长期记忆标记为已撤回');
    // 首屏只能有一个入口，不能直接露出确认按钮
    expect(html).not.toContain('确认遗忘全部');
  });

  it('第一次点击进入二次确认（不执行），勾选之前确认按钮禁用', () => {
    const stepOne = forgetReducer(INITIAL_FORGET, { type: 'begin' });
    expect(stepOne.step).toBe('confirm');
    expect(stepOne.ack).toBe(false);
    expect(canSubmitForget(stepOne)).toBe(false);

    const html = renderDanger(stepOne);
    expect(html).toContain('二次确认：遗忘全部记忆');
    expect(html).toContain('从数据库里永久删除当前账号的记忆');
    // 影响面按真删写：所有 kind 的 MemoryRow 都删除，不是只有「长期记忆（断言）」。
    expect(html).toContain('记忆行（情节 / 断言 / 程序三类都有');
    expect(html).toContain('情节片段');
    expect(html).not.toContain('用户请求清除');
    expect(html).not.toContain('标记已撤回');
    expect(html).not.toContain('长期记忆（断言）');
    expect(html).toMatch(/<button[^>]*disabled[^>]*>确认遗忘全部<\/button>/);

    // 只勾选、不提交：状态是 confirm + ack，仍未调用接口
    const acked = forgetReducer(stepOne, { type: 'ack', value: true });
    expect(canSubmitForget(acked)).toBe(true);
    expect(acked.step).toBe('confirm');
  });

  it('受理只进入「正在清理」，计数只从 purge/status 拿', () => {
    const acked = forgetReducer(forgetReducer(INITIAL_FORGET, { type: 'begin' }), {
      type: 'ack',
      value: true,
    });
    const pending = forgetReducer(acked, { type: 'submit' });
    expect(pending.pending).toBe(true);
    expect(pending.counts).toBeNull();
    // 请求阶段进行中重复提交不产生副作用
    expect(forgetReducer(pending, { type: 'submit' })).toEqual(pending);

    // 受理 ≠ 完成
    const accepted = forgetReducer(pending, { type: 'accepted', accepted: ACCEPTED });
    expect(accepted.step).toBe('purging');
    expect(isForgetPolling(accepted)).toBe(true);
    expect(accepted.counts).toBeNull();
    expect(accepted.eventsCancelled).toBe(3);
    expect(accepted.tombstoneId).toBe('purge_1');

    const purgingHtml = renderDanger(accepted);
    expect(purgingHtml).toContain('data-testid="mem-forget-purging"');
    expect(purgingHtml).toContain('已提交删除，正在后台清理');
    expect(purgingHtml).not.toContain('data-testid="mem-forget-count-line"');

    // 轮询到 done 才有真实计数
    const done = forgetReducer(accepted, { type: 'poll', decision: 'done', item: DONE_ITEM });
    expect(done.step).toBe('done');
    const html = renderDanger(done);
    expect(html).toContain('data-testid="mem-forget-result"');
    expect(html).toContain('已删除 43 条记忆');
    expect(html).toContain('7 条情节');
    expect(html).toContain('无法撤销');
    expect(html).not.toContain('软清除');
  });

  it('取消回到初始态；失败保留二次确认并显示原因', () => {
    const confirm = forgetReducer(INITIAL_FORGET, { type: 'begin' });
    expect(forgetReducer(confirm, { type: 'cancel' })).toEqual(INITIAL_FORGET);

    const failed = forgetReducer(confirm, {
      type: 'failed',
      error: {
        reason: '服务端内部错误',
        hint: '可以重试',
        retriable: true,
        code: 'internal',
        detail: null,
        traceId: null,
      },
    });
    expect(failed.step).toBe('confirm');
    expect(failed.pending).toBe(false);
    expect(failed.error?.reason).toBe('服务端内部错误');
  });

  it('未勾选时 ack 变化被忽略（confirm 之外不接受勾选）', () => {
    expect(forgetReducer(INITIAL_FORGET, { type: 'ack', value: true })).toEqual(INITIAL_FORGET);
    const acked = forgetReducer(
      forgetReducer(INITIAL_FORGET, { type: 'begin' }),
      { type: 'ack', value: true },
    );
    expect(forgetReducer(acked, { type: 'submit' }).pending).toBe(true);
  });
});

/* ------------------------------------------------------------------ 术语 */

describe('术语统一：意识条目', () => {
  const stepConfirm = forgetReducer(INITIAL_FORGET, { type: 'begin' });
  const renders: Array<[string, string]> = [
    ['首屏', renderDanger(INITIAL_FORGET)],
    ['二次确认', renderDanger(stepConfirm)],
    ['清理中', renderDanger(forgetReducer(forgetReducer(forgetReducer(stepConfirm, { type: 'ack', value: true }), { type: 'submit' }), { type: 'accepted', accepted: ACCEPTED }))],
    ['结果态', renderDanger(forgetReducer(forgetReducer(forgetReducer(forgetReducer(stepConfirm, { type: 'ack', value: true }), { type: 'submit' }), { type: 'accepted', accepted: ACCEPTED }), { type: 'poll', decision: 'done', item: DONE_ITEM }))],
    ['整页', renderToStaticMarkup(h(MemoryPage, {}))],
  ];

  it('只说「意识条目」，不混「觉察记录」/「awareness」', () => {
    expect(AWARENESS_TERM).toBe('意识条目');
    for (const [where, markup] of renders) {
      if (where === '清理中') {
        // 清理中/失败态不提各表的明细（只讲状态与计数），所以只禁止旧词。
        expect(markup, where).not.toContain('觉察');
        continue;
      }
      expect(markup, where).toContain(AWARENESS_TERM);
      expect(markup, where).not.toContain('觉察');
      expect(markup, where).not.toContain('awareness');
      expect(markup, where).not.toContain('Awareness');
    }
  });

  it('遗忘影响面四处提法一致（不出现同物异名）', () => {
    const text = renders.map(([, markup]) => markup).join('');
    // 「意识条目」的每次出现都必须是这个词本身，不能被别的写法替换
    expect((text.match(/意识条目/g) ?? []).length).toBeGreaterThanOrEqual(3);
  });
});

/* ------------------------------------------------------------------ 调参 tab */

describe('「记忆与学习」调参 tab', () => {
  const html = renderToStaticMarkup(h(MemorySettingsTab, { onBack: () => undefined }));

  it('四个参数与它们的配置键都列出来', () => {
    expect(html).toContain('relative_score_floor');
    expect(html).toContain('rerank_top_n');
    expect(html).toContain('recency_half_life_days');
    expect(html).toContain('max_retention_days');
    expect(html).toContain('召回相关性下限');
    expect(html).toContain('精排头部条数');
    expect(html).toContain('时间衰减半衰期');
    expect(html).toContain('最长保留天数');
  });

  it('文案诚实：已接线、写清生效时机，并把两点例外说明白', () => {
    // 接线后页面必须说"已生效"，而不是旧的"未接线"
    expect(html).toContain('生效状态：已接线');
    expect(html).not.toContain('未接线');
    expect(html).not.toContain('接线由另一个任务修复中');
    expect(html).not.toContain('本页不承诺修改会生效');
    // 生效时机要具体：下一轮对话 / 下一个后台事件
    expect(html).toContain('下一轮');
    expect(html).toContain('下一个后台事件');
    // 例外一：没配重排模型时 rerank_top_n 不生效，必须明说原因
    expect(html).toContain('rerank_top_n');
    expect(html).toContain('不生效');
    expect(html).toContain('LING_RERANK');
    // 例外二：保留期是硬上限，调小立即生效、调大只影响之后写入的记忆
    expect(html).toContain('硬上限');
    expect(html).toContain('之后写入');
    // 常量本身也不许再写"未接线"
    expect(MEMORY_POLICY_STATUS).not.toContain('未接线');
  });

  it('发布提示同样写真实生效时机，并带上重排例外', () => {
    expect(MEMORY_POLICY_PUBLISHED_MESSAGE).toContain('下一轮对话起生效');
    expect(MEMORY_POLICY_PUBLISHED_MESSAGE).toContain('LING_RERANK');
    // 旧文案说"本次修改不会改变她的记忆行为"——接线后这句反过来变成假话
    expect(MEMORY_POLICY_PUBLISHED_MESSAGE).not.toContain('不会改变');
  });

  it('字段提示写清 rerank 与保留期的真实边界（不承诺不存在的效果）', () => {
    const rerankHint = html.includes('LING_RERANK_*');
    expect(rerankHint).toBe(true);
    expect(html).toContain('没配时这一项不生效');
    expect(html).toContain('调大只影响之后写入的记忆');
  });

  it('调参 tab 在 /memory?tab=settings 下才挂载（query 深链）', () => {
    expect(memoryTabFromHref('/memory?tab=settings')).toBe('settings');
    // SSR 下 useLocationHref 的 server snapshot 是 '/'，所以只渲染内容 tab；
    // 深链行为由 E2E 在真实浏览器里断言。
    const page = renderToStaticMarkup(h(MemoryPage, {}));
    expect(page).not.toContain('data-testid="mem-settings"');
  });
});

/* ------------------------------------------------------------------ 工具 */

describe('展示工具', () => {
  it('绝对时间固定为 YYYY-MM-DD HH:mm', () => {
    const date = new Date(2026, 10, 1, 8, 5, 0);
    expect(formatAbsoluteTime(date.toISOString())).toBe('2026-11-01 08:05');
    expect(formatAbsoluteTime(null)).toBe('时间未知');
    expect(formatAbsoluteTime('not-a-date')).toBe('时间未知');
  });

  it('相对时间分档，未来时间不冒充过去', () => {
    const now = new Date('2026-11-01T12:00:00Z');
    const minutesAgo = (minutes: number) => new Date(now.getTime() - minutes * 60_000).toISOString();
    expect(formatRelativeTime(minutesAgo(0), now)).toBe('刚刚');
    expect(formatRelativeTime(minutesAgo(3), now)).toBe('3 分钟前');
    expect(formatRelativeTime(minutesAgo(60 * 3), now)).toBe('3 小时前');
    expect(formatRelativeTime(minutesAgo(60 * 24 * 2), now)).toBe('2 天前');
    expect(formatRelativeTime(minutesAgo(60 * 24 * 45), now)).toBe('1 个月前');
    expect(formatRelativeTime('2026-11-02T00:00:00Z', now)).toBe('未来时间');
    expect(formatRelativeTime(null, now)).toBe('');
  });

  it('置信度只显示整数百分比', () => {
    expect(confidenceLabel(0.8)).toBe('置信度 80%');
    expect(confidenceLabel(0.123)).toBe('置信度 12%');
    expect(confidenceLabel('nonsense')).toBe('置信度未知');
  });

  it('来源与 kind 的中文表覆盖契约枚举', () => {
    for (const origin of [
      'simulated',
      'user_statement',
      'external_observation',
      'verified_source',
      'tool_receipt',
      'model_inference',
    ]) {
      expect(originLabel(origin)).not.toBe(origin);
    }
    for (const kind of ['episode', 'assertion', 'procedure']) {
      expect(kindLabel(kind)).not.toBe(kind);
    }
    // 认不出来的值原样显示，不吞
    expect(originLabel('weird')).toBe('weird');
    expect(kindLabel('weird')).toBe('weird');
    expect(coreOriginLabel('manual')).toBe('手动写入');
    expect(coreOriginLabel('weird')).toBe('weird');
  });

  it('本地搜索仅匹配批次正文，可同时查多个词并统一大小写与全半角', () => {
    const row = { ...MEM_A, text: 'ＡＩ 项目：她住在杭州' };
    expect(searchLoadedMemories([row, MEM_C_ARCHIVED], 'ai  杭州')).toEqual([row]);
    expect(searchLoadedMemories([row], '杭州 苏州')).toEqual([]);
    expect(searchLoadedMemories([row], row.memory_id)).toEqual([]);
    expect(searchLoadedMemories([row], '  ')).toEqual([row]);
  });

  it('withNode 帮助函数防止空渲染的假绿', () => {
    expect(withNode('x')).toContain('x');
  });
});

/* ------------------------------------------------------------- 真删文案 */

describe('危险区文案：如实写「真删」，不出现软清除的说法', () => {
  const states: Array<[string, ForgetState]> = [
    ['首屏', INITIAL_FORGET],
    ['二次确认', forgetReducer(INITIAL_FORGET, { type: 'begin' })],
    ['清理中', toStep('purging')],
    ['完成', toStep('done')],
    ['失败', toStep('failed')],
    ['超时', toStep('timeout')],
    ['整页', INITIAL_FORGET],
  ];

  it('任何状态下都不出现「不会删除数据库里的行」「软清除」', () => {
    for (const [where, state] of states) {
      const markup =
        where === '整页' ? renderToStaticMarkup(h(MemoryPage, {})) : renderDanger(state);
      expect(markup, where).not.toContain('不会删除数据库里的行');
      expect(markup, where).not.toContain('软清除');
      expect(markup, where).not.toContain('标记为已撤回');
    }
  });

  it('首屏写明真删哪些数据、后台完成、只留一条不含内容的删除记录', () => {
    const html = renderDanger(INITIAL_FORGET);
    expect(html).toContain('从数据库里真正删除');
    for (const term of ['记忆', '情节', '核心记忆', '向量', '实体关联', '检索记录']) {
      expect(html, term).toContain(term);
    }
    expect(html).toContain(AWARENESS_TERM);
    // 删除在后台完成，可能几秒到几分钟
    expect(html).toContain('删除在后台完成');
    expect(html).toContain('几秒到几分钟');
    // 只留下一条不含内容的删除记录，用途是防备份恢复后复活
    expect(html).toContain('不含任何内容');
    expect(html).toContain('防止备份恢复后内容复活');
  });

  it('二次确认条目写「删除」，不写「标记已撤回」', () => {
    const html = renderDanger(forgetReducer(INITIAL_FORGET, { type: 'begin' }));
    expect(html).toContain('data-testid="mem-danger-confirm-list"');
    expect(html).toContain('从库里删除');
    expect((html.match(/从库里删除/g) ?? []).length).toBeGreaterThanOrEqual(5);
    expect(html).not.toContain('标记已撤回');
    // 旧版的软删除清单项不能再出现
    expect(html).not.toContain('→ 归档，退出检索');
    expect(html).not.toContain('→ 失效');
    expect(html).not.toContain('→ 停用（不再每轮注入）');
  });
});

/* ------------------------------------------------------------- 删除进度 */

describe('删除进度：轮询 purge/status，有上限、可卸载', () => {
  afterEach(() => {
    vi.useRealTimers();
  });

  it('轮询上限是有限的正整数（不无限轮询）', () => {
    expect(PURGE_POLL_MAX_ATTEMPTS).toBeGreaterThan(0);
    expect(PURGE_POLL_MAX_ATTEMPTS).toBeLessThanOrEqual(60);
    expect(PURGE_POLL_INTERVAL_MS).toBeGreaterThan(0);
  });

  it('decidePurgePoll 按墓碑匹配，认不出的状态按「还在进行」', () => {
    expect(decidePurgePoll({ items: [purgeItem()] }, 'purge_1').decision).toBe('continue');
    expect(decidePurgePoll({ items: [DONE_ITEM] }, 'purge_1').decision).toBe('done');
    expect(decidePurgePoll({ items: [FAILED_ITEM] }, 'purge_1').decision).toBe('failed');
    // 别的墓碑不算
    expect(decidePurgePoll({ items: [DONE_ITEM] }, 'purge_other').decision).toBe('gone');
    expect(decidePurgePoll({ items: [] }, 'purge_1').decision).toBe('gone');
    expect(decidePurgePoll({ items: [purgeItem({ state: 'future_state' })] }, 'purge_1').decision).toBe(
      'continue',
    );
  });

  it('pollForgetProgress 在 done 时停下；连续 running 时只查这么多次', async () => {
    vi.useFakeTimers();
    const handler = vi.fn(async () => ({ items: [purgeItem({ state: 'running' })] }));
    const updates: string[] = [];
    const promise = pollForgetProgress({
      tombstoneId: 'purge_1',
      handler,
      intervalMs: 100,
      attempts: 4,
      isCancelled: () => false,
      onUpdate: (result) => updates.push(result.decision),
    });
    await vi.advanceTimersByTimeAsync(1_000);
    await promise;
    expect(handler).toHaveBeenCalledTimes(4);
    expect(updates.at(-1)).toBe('gone');
    // 之后不再有调用（不是无限轮询）
    await vi.advanceTimersByTimeAsync(10_000);
    expect(handler).toHaveBeenCalledTimes(4);
  });

  it('完成态显示真实计数，失败态给出可重试按钮', () => {
    const done = renderDanger(toStep('done'));
    expect(done).toContain('已删除 43 条记忆');
    expect(done).toContain('7 条情节');
    expect(done).not.toContain('清理失败');

    const failed = renderDanger(toStep('failed'));
    expect(failed).toContain('data-testid="mem-forget-failed"');
    expect(failed).toContain('data-testid="mem-forget-error-code"');
    expect(failed).toContain('OperationalError');
    expect(failed).toContain('重试删除');
    expect(canRetryForget(toStep('failed'))).toBe(true);
    // 只读的被删内容：失败提示里没有计数
    expect(failed).not.toContain('已删除');
  });

  it('失败后重试会重新走两段式（新墓碑），而不是直接说完成', () => {
    const failed = toStep('failed');
    const retried = forgetReducer(failed, { type: 'retry' });
    expect(retried.step).toBe('confirm');
    expect(retried.pending).toBe(true);
    expect(retried.tombstoneId).toBeNull();
    const acceptedAgain = forgetReducer(retried, {
      type: 'accepted',
      accepted: { ...ACCEPTED, tombstone_id: 'purge_2' },
    });
    expect(acceptedAgain.step).toBe('purging');
    expect(acceptedAgain.tombstoneId).toBe('purge_2');
  });

  it('超时说明「仍在进行」：既不说失败，也不说完成', () => {
    const html = renderDanger(toStep('timeout'));
    expect(html).toContain('data-testid="mem-forget-pending"');
    expect(html).toContain('清理仍在进行，稍后刷新查看');
    expect(html).toContain(`${PURGE_POLL_MAX_ATTEMPTS}`);
    expect(html).not.toContain('已删除');
    expect(html).not.toContain('清理失败');
  });

  it('旧后端（只回 retracted）如实说「只做了软清除」，不假装已真删', () => {
    const state = forgetReducer(
      forgetReducer(
        forgetReducer(forgetReducer(INITIAL_FORGET, { type: 'begin' }), { type: 'ack', value: true }),
        { type: 'submit' },
      ),
      { type: 'legacy', retracted: 5 },
    );
    expect(state.step).toBe('unsupported');
    const html = renderDanger(state);
    expect(html).toContain('data-testid="mem-forget-unsupported"');
    expect(html).toContain('这次只做了软清除');
    expect(html).toContain('原文还留在库里');
    expect(isForgetAccepted({ retracted: 5 })).toBe(false);
    expect(isForgetAccepted(ACCEPTED)).toBe(true);
  });

  it('计数文案只列真实非零项；全零时不说「删成功了」', () => {
    expect(describePurgeCounts(purgeCountsOf(DONE_ITEM))).toBe(
      '已删除 43 条记忆、7 条情节、2 条核心记忆、1 条意识条目、43 条向量、12 条实体关联、5 条检索记录。',
    );
    const zero = describePurgeCounts(purgeCountsOf(null));
    expect(zero).toContain('没有删到任何行');
    expect(zero).not.toContain('已删除');
  });

  it('提交阶段按钮文案是「正在提交…」（不让人以为又要点一次）', () => {
    const submitting = forgetReducer(
      forgetReducer(
        forgetReducer(INITIAL_FORGET, { type: 'begin' }),
        { type: 'ack', value: true },
      ),
      { type: 'submit' },
    );
    expect(forgetButtonLabel(submitting)).toBe('正在提交…');
    expect(forgetButtonLabel(INITIAL_FORGET)).toBe('确认遗忘全部');
  });

  it('卸载后不再继续轮询（fake timers 断言调用次数不再增长）', async () => {
    vi.useFakeTimers();
    const handler = vi.fn(async () => ({ items: [purgeItem({ state: 'running' })] }));
    let cancelled = false;
    const updates: string[] = [];
    const promise = pollForgetProgress({
      tombstoneId: 'purge_1',
      handler,
      intervalMs: 100,
      attempts: PURGE_POLL_MAX_ATTEMPTS,
      isCancelled: () => cancelled,
      onUpdate: (result) => updates.push(result.decision),
    });
    await vi.advanceTimersByTimeAsync(300);
    const before = handler.mock.calls.length;
    expect(before).toBeGreaterThan(0);

    // 模拟卸载：容器 effect 的 cleanup 会把 cancelled 置真并清掉定时器
    cancelled = true;
    await vi.advanceTimersByTimeAsync(100 * PURGE_POLL_MAX_ATTEMPTS * 3);
    await promise;
    expect(handler.mock.calls.length).toBe(before);
    // 取消之后一次回调都不许发生（卸载后 setState 就是 act 警告的来源）
    expect(updates.length).toBe(before);
    expect(vi.getTimerCount()).toBe(0);
    vi.useRealTimers();
  });

  /**
   * 组件级验证：仓库没有 jsdom（见 `dashboard.test.ts` 的取舍），所以这里
   * 只有在真有 DOM 时才挂载；没有就直接跳过并说明原因，不假装测过。
   */
  const hasDom = typeof document !== 'undefined';
  it.skipIf(!hasDom)('组件卸载后，容器的轮询 effect 被清掉', async () => {
    vi.useFakeTimers();
    vi.resetModules();
    const React = await import('react');
    const { createRoot } = await import('react-dom/client');
    const actual = await vi.importActual<typeof import('./api')>('./api');
    const purgeStatus = vi.fn(async () => ({ items: [purgeItem({ state: 'running' })] }));
    vi.doMock('./api', () => ({
      ...actual,
      api: {
        ...actual.api,
        forgetAllMemories: async () => ACCEPTED,
        purgeStatus,
        listMemories: async () => listResponse([]),
        listCoreMemory: async () => coreResponse([]),
      },
    }));
    try {
      const { MemoryContent } = await import('./components/MemoryPage');
      const container = document.createElement('div');
      const root = createRoot(container);
      await React.act(async () => {
        root.render(React.createElement(MemoryContent));
      });
      await React.act(async () => {
        container.querySelector<HTMLButtonElement>('[data-testid="mem-danger"] button.mem-danger__start')?.click();
      });
      await React.act(async () => {
        container.querySelector<HTMLInputElement>('[data-testid="mem-danger"] input[type="checkbox"]')?.click();
      });
      await React.act(async () => {
        container.querySelector<HTMLButtonElement>('[data-testid="mem-danger"] .mem-danger__confirm-button')?.click();
      });
      await React.act(async () => {
        await vi.advanceTimersByTimeAsync(PURGE_POLL_INTERVAL_MS * 3);
      });
      const before = purgeStatus.mock.calls.length;
      await React.act(async () => {
        root.unmount();
      });
      await vi.advanceTimersByTimeAsync(PURGE_POLL_INTERVAL_MS * PURGE_POLL_MAX_ATTEMPTS * 2);
      expect(purgeStatus.mock.calls.length).toBe(before);
      expect(vi.getTimerCount()).toBe(0);
    } finally {
      vi.doUnmock('./api');
      vi.resetModules();
      vi.useRealTimers();
    }
  });
});


/* ------------------------------------------------------------ 记忆星图模型 */

function starMemory(
  id: string,
  text: string,
  created_at: string | null,
  extra: Partial<MemoryRecord> = {},
): MemoryRecord {
  return {
    ...MEM_A,
    memory_id: id,
    text,
    created_at,
    source_event_ids: [],
    ...extra,
  };
}

function importedAt(
  recordId: string,
  occurredAt: string | null,
  createdAt: string,
  sessionId = 'session_same',
): NonNullable<MemoryRecord['import_source']> {
  return {
    source: 'astrbot_memory_companion',
    record_id: recordId,
    memory_type: 'event',
    platform: 'qq',
    session_id: sessionId,
    bot_qq: '100200300',
    owner_qq: '100200301',
    occurred_at: occurredAt,
    created_at: createdAt,
    updated_at: createdAt,
    valid_from: null,
    valid_to: null,
  };
}

const chart = (rows: MemoryRecord[]): StarChartModel =>
  buildStarChartModel(rows, kindLabel, originLabel, labelVisibility);

function labelVisibility(value: string): string {
  return value;
}

describe('记忆星图模型：时间、月份与依据', () => {
  it('横轴按实际时间间隔连续排布，不把月份拉成等宽格子', () => {
    const model = chart([
      starMemory('a', '一月一日', '2025-01-01T00:00:00Z'),
      starMemory('b', '一月十一日', '2025-01-11T00:00:00Z'),
      starMemory('c', '三月二十二日', '2025-03-22T00:00:00Z'),
    ]);
    const a = model.nodeMap.a!;
    const b = model.nodeMap.b!;
    const c = model.nodeMap.c!;
    expect(b.xPx - a.xPx).toBeGreaterThan(0);
    expect(c.xPx - b.xPx).toBeGreaterThan(0);
    // 10 天对 70 天，比例应接近 1:7；等宽月份会把它们画成一样宽。
    expect((c.xPx - b.xPx) / (b.xPx - a.xPx)).toBeGreaterThan(6.5);
    expect((c.xPx - b.xPx) / (b.xPx - a.xPx)).toBeLessThan(7.5);
  });

  it('年份、轨道与卡片内容来自记录本身', () => {
    const model = chart([
      starMemory('ep', '去河边看展', '2025-05-02T10:00:00Z', { kind: 'episode' }),
      starMemory('as', '她喜欢桂花', '2025-05-03T10:00:00Z', { kind: 'assertion' }),
      starMemory('pr', '先翻日程再看记忆', '2025-05-04T10:00:00Z', { kind: 'procedure' }),
      starMemory('ot', '神秘类型', '2025-05-05T10:00:00Z', { kind: 'mystery' }),
    ]);
    expect(model.lanes.map((lane) => lane.id)).toEqual(['episode', 'assertion', 'procedure', 'other']);
    expect(model.nodeMap.ep!.lane).toBe('episode');
    expect(model.nodeMap.as!.lane).toBe('assertion');
    expect(model.nodeMap.pr!.lane).toBe('procedure');
    expect(model.nodeMap.ot!.lane).toBe('other');
    expect(model.yearTicks.map((tick) => tick.year)).toEqual([2025]);
    expect(model.nodeMap.ep!.beats[0]?.detail).toContain('2025-05-02');
    expect(model.nodeMap.ep!.beats[1]?.detail).toBe('去河边看展');
  });

  it('同年同月与跨年同月分开记录，弧线标签说明是哪种关系', () => {
    const model = chart([
      starMemory('j25a', '一月第一件事', '2025-01-05T00:00:00Z'),
      starMemory('j25b', '一月第二件事', '2025-01-20T00:00:00Z'),
      starMemory('j26', '次年一月', '2026-01-10T00:00:00Z'),
    ]);
    expect(model.sameYearMonths).toContain(1);
    expect(model.crossYearMonths).toContain(1);
    expect(model.monthYears[1]).toEqual([2025, 2026]);
    expect(model.lunarArcs.map((arc) => arc.kind)).toEqual(['same-year', 'cross-year']);
    expect(model.lunarArcs[0]?.label).toBe('2025·1月同月');
    expect(model.lunarArcs[1]?.label).toBe('1月跨年 2025→2026');
  });

  it('导入条目缺发生时间时进入未知列，不拿记下时间顶替', () => {
    const model = chart([
      starMemory('dated', '有发生时间', '2026-06-01T00:00:00Z', {
        import_source: importedAt('r1', '2024-05-10T00:00:00Z', '2026-06-01T00:00:00Z'),
      }),
      starMemory('unknown', '只有记下时间', '2026-07-01T00:00:00Z', {
        import_source: importedAt('r2', null, '2026-07-01T00:00:00Z'),
      }),
      starMemory('plain', '普通记忆', '2026-08-01T00:00:00Z'),
    ]);
    expect(model.unknownDateCount).toBe(1);
    expect(model.nodeMap.unknown!.dateKind).toBe('未知');
    expect(model.nodeMap.unknown!.timestamp).toBeNull();
    expect(model.nodeMap.unknown!.month).toBeNull();
    expect(model.nodeMap.unknown!.xPx).toBeGreaterThan(model.nodeMap.plain!.xPx);
    expect(model.nodeMap.dated!.dateKind).toBe('发生');
    expect(model.nodeMap.plain!.dateKind).toBe('记下');
    expect(model.monthCounts[7]).toBeUndefined();
    expect(model.monthCounts[8]).toBe(1);
  });

  it('纠正链与共享来源事件各自成线，同地点或同旧会话不算同一事件', () => {
    const model = chart([
      starMemory('old', '以前说周三闭馆', '2025-01-01T00:00:00Z', {
        superseded_by: 'new',
      }),
      starMemory('new', '其实周四闭馆', '2025-02-01T00:00:00Z', {
        supersedes: 'old',
      }),
      starMemory('eventA', '同一次展览的见闻', '2025-03-01T00:00:00Z', {
        source_event_ids: ['evt_shared'],
      }),
      starMemory('eventB', '同一次展览的收据', '2025-03-02T00:00:00Z', {
        source_event_ids: ['evt_shared'],
      }),
      starMemory('samePlaceA', '河畔展馆五月换展', '2025-04-01T00:00:00Z', {
        source_event_ids: ['evt_place_a'],
        import_source: importedAt('p1', '2025-04-01T00:00:00Z', '2025-04-02T00:00:00Z', 'session_shared'),
      }),
      starMemory('samePlaceB', '河畔展馆的咖啡', '2025-04-03T00:00:00Z', {
        source_event_ids: ['evt_place_b'],
        import_source: importedAt('p2', '2025-04-03T00:00:00Z', '2025-04-04T00:00:00Z', 'session_shared'),
      }),
    ]);
    const corrections = model.causalEdges.filter((edge) => edge.kind === 'correction');
    const sources = model.causalEdges.filter((edge) => edge.kind === 'source');
    expect(corrections).toHaveLength(1);
    expect(corrections[0]).toMatchObject({ from: 'old', to: 'new', reason: '纠正链' });
    expect(sources).toHaveLength(1);
    expect(sources[0]).toMatchObject({ from: 'eventA', to: 'eventB', reason: '同源事件', evidence: 'evt_shared' });
    expect(model.causalEdges.some((edge) => edge.from === 'samePlaceA' && edge.to === 'samePlaceB')).toBe(false);
  });

  it('显微镜先区分发生与记下，再讲依据和前后经过', () => {
    const row = starMemory('imported', '展览上拿到一张明信片', '2026-06-01T00:00:00Z', {
      import_source: importedAt('r1', '2024-05-10T00:00:00Z', '2026-06-01T00:00:00Z'),
      supersedes: 'older',
      source_event_ids: ['evt_show'],
    });
    const beats = buildMemoryMicroBeats(row, kindLabel, originLabel, labelVisibility);
    expect(beats[0]?.kind).toBe('time');
    expect(beats[0]?.detail).toContain('2024-05-10');
    expect(beats[0]?.detail).toContain('2026-06-01');
    expect(beats[1]?.detail).toBe(row.text);
    expect(beats[2]?.detail).toContain('evt_show');
    expect(beats[2]?.detail).toContain('r1');
    expect(beats.at(-1)?.kind).toBe('evolution');

    const unknown = starMemory('u', '不知道哪天发生的', '2026-06-01T00:00:00Z', {
      import_source: importedAt('r2', null, '2026-06-01T00:00:00Z'),
    });
    const unknownBeats = buildMemoryMicroBeats(unknown, kindLabel, originLabel, labelVisibility);
    expect(unknownBeats[0]?.title).toBe('只有记下时间，没有发生时间');
    expect(unknownBeats[0]?.detail).toContain('2026-06-01');
    expect(unknownBeats[0]?.detail).not.toContain('发生于');
  });

  it('相关跳读只返回可核对的关系，不重复同一条', () => {
    const model = chart([
      starMemory('a', '旧说法', '2025-01-01T00:00:00Z', { superseded_by: 'b', source_event_ids: ['evt_1'] }),
      starMemory('b', '新说法', '2025-02-01T00:00:00Z', { supersedes: 'a' }),
      starMemory('c', '同月', '2025-01-15T00:00:00Z'),
      starMemory('d', '同一次对话里的另一条', '2025-03-01T00:00:00Z', { source_event_ids: ['evt_1'] }),
    ]);
    const links = connectedStarEntries(model, 'a');
    expect(links.filter((link) => link.kind === 'correction')).toHaveLength(1);
    expect(links.filter((link) => link.kind === 'source')).toHaveLength(1);
    expect(links.every((link) => link.row.memory_id !== 'a')).toBe(true);
    expect(links.find((link) => link.kind === 'correction')?.reason).toContain('纠正链');
    expect(links.find((link) => link.kind === 'source')?.reason).toContain('evt_1');
    expect(links.find((link) => link.kind === 'source')?.row.memory_id).toBe('d');
  });

  it('MemoryListSection 默认渲染列表视图而非第二个星图', () => {
    const html = renderToStaticMarkup(
      h(MemoryListSection, {
        state: ok(listResponse([MEM_A])),
        include: null,
        flags: FLAGS_OFF,
        onFlagsChange: () => undefined,
        limit: 50,
        onLimitChange: () => undefined,
        filters: DEFAULT_FILTERS,
        onFiltersChange: () => undefined,
        handlers: HANDLERS,
        onReload: () => undefined,
      }),
    );
    expect(html).toContain('data-testid="mem-results"');
    expect(html).toContain('mem-index__rows');
    expect(html).not.toContain('data-testid="mem-star-canvas"');
  });

  it('MemoryFocusLens 不重复渲染正文，也不在侧边卡片使用上下尖角类', () => {
    const row = starMemory('lens_a', '唯一的镜片正文内容', '2025-05-01T00:00:00Z');
    const model = chart([row]);
    const affinity = starAffinity(model, row.memory_id)!;
    const html = renderToStaticMarkup(
      h(MemoryFocusLens, {
        model,
        affinity,
        row,
        kindText: kindLabel,
        originText: originLabel,
        statusText: () => null,
        onSelectMemory: () => undefined,
        onOpenDetail: () => undefined,
        onClose: () => undefined,
      }),
    );
    expect(html.split(row.text).length - 1).toBe(2); // 1x in aria-label + 1x in title heading
    expect(html).toContain('mem-lens--side');
    expect(html).not.toContain('mem-lens--below');
    expect(html).not.toContain('mem-lens--above');
  });
});
