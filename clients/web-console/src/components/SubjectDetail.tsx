/**
 * 一个人的详情：账号（含完整外部 ID 与验证状态）、关系事件、可见记忆。
 *
 * ## 为什么完整 ID 只在这里出现
 *
 * 列表要回答「这个人是谁、挂了几个号」，详情要回答「具体是哪几个号」。
 * 前一个问题需要短（尾号 + 平台 + 数量），后一个问题需要精确（完整 ID +
 * 证明方式）。把两者压在同一行，是上一版姓名被数字淹没的原因。
 *
 * ## 三段各自独立加载
 *
 * 三段用不同的可见范围（账号按整组、事件只给本人、记忆按可见性），其中任何
 * 一段失败都不该拖垮另两段——所以每段自带加载/失败/重试，不共用一个 loading。
 */

import { useEffect, useRef, useState } from 'react';
import { api } from '../api';
import { explainError, type ExplainedError } from '../errors';
import { groupPath } from '../groupSessions';
import { accountProofLabel } from '../relationshipDetail';
import type { SubjectDetailItems, SubjectDetailPage, SubjectDetailSection } from '../relationshipDetail';
import { platformLabel } from '../relationshipSummary';

function useDetailSection<K extends SubjectDetailSection>(
  subjectId: string,
  section: K,
  visible: boolean,
) {
  const [opened, setOpened] = useState(visible);
  useEffect(() => {
    if (visible) setOpened(true);
  }, [visible]);
  const [page, setPage] = useState<SubjectDetailPage<SubjectDetailItems[K]> | null>(null);
  const [loading, setLoading] = useState(true);
  const [error, setError] = useState<ExplainedError | null>(null);
  const [attempt, setAttempt] = useState(0);
  const controller = useRef<AbortController | null>(null);
  const loadingMore = useRef(false);

  useEffect(() => {
    if (!opened) return;
    const active = new AbortController();
    controller.current = active;
    setLoading(true);
    setError(null);
    setPage(null);
    void api.subjectDetails(subjectId, section, null, active.signal)
      .then((next) => { if (!active.signal.aborted) setPage(next); })
      .catch((err: unknown) => {
        if (!active.signal.aborted) setError(explainError(err));
      })
      .finally(() => {
        if (!active.signal.aborted) setLoading(false);
      });
    return () => active.abort();
  }, [subjectId, section, attempt, opened]);

  const loadMore = async () => {
    if (!page?.next_cursor || loading || loadingMore.current) return;
    loadingMore.current = true;
    const signal = controller.current?.signal;
    setLoading(true);
    setError(null);
    try {
      const next = await api.subjectDetails(subjectId, section, page.next_cursor, signal);
      if (signal?.aborted) return;
      setPage((current) => (
        current && current.access === next.access
          ? { ...next, items: [...current.items, ...next.items] }
          : next
      ));
    } catch (err) {
      if (!signal?.aborted) setError(explainError(err));
    } finally {
      loadingMore.current = false;
      if (!signal?.aborted) setLoading(false);
    }
  };

  const retry = () => {
    if (page?.next_cursor) {
      void loadMore();
    } else {
      setAttempt((current) => current + 1);
    }
  };

  return { page, loading, error, loadMore, retry, refresh: () => setAttempt((current) => current + 1) };
}

const INTERACTION_LABELS: Record<string, string> = {
  warmth: '温暖的互动',
  shared_experience: '共同经历',
  conflict: '一次分歧',
  repair: '修复关系',
  boundary: '表达边界',
  disclosure: '分享心事',
};

const ORIGIN_LABELS: Record<string, string> = {
  user_statement: '用户陈述',
  external_observation: '外部观察',
  verified_source: '已验证来源',
  tool_receipt: '工具回执',
  model_inference: '模型推断',
  simulated: '模拟',
};

function dateLabel(value: string | null): string {
  if (!value) return '时间未知';
  const date = new Date(value);
  return Number.isNaN(date.getTime()) ? '时间未知' : date.toLocaleString('zh-CN', { hour12: false });
}

interface SectionStatusProps {
  label: string;
  loading: boolean;
  error: ExplainedError | null;
  hasMore: boolean;
  retry: () => void;
  loadMore: () => Promise<void>;
}

function SectionStatus({ label, loading, error, hasMore, retry, loadMore }: SectionStatusProps) {
  return (
    <>
      {error ? (
        <p className="identity-detail__error" role="alert">
          {error.reason} <button type="button" className="button button--small" onClick={retry}>重试</button>
        </p>
      ) : null}
      {loading ? <p className="page__hint">加载中…</p> : null}
      {hasMore && !error ? (
        <button
          type="button"
          className="button button--small"
          disabled={loading}
          onClick={() => void loadMore()}
          aria-label={`加载更多${label}`}
        >
          加载更多
        </button>
      ) : null}
    </>
  );
}

/**
 * 证明状态的**视觉分级**：已验证是绿、未验证是警告色、未知是灰。
 *
 * 三档必须可分——「待验证」和「状态未知」不是同一件事，前者是等一个人确认，
 * 后者是我们没有这个信息。用同一个灰色徽章表达两者，等于把「不知道」说成
 * 「还在等」。
 */
function proofBadge(proof: string): { className: string; label: string } {
  const label = accountProofLabel(proof);
  if (label === '已证明') return { className: 'badge badge--ok', label };
  if (label === '待验证') return { className: 'badge badge--warn', label };
  return { className: 'badge badge--muted', label };
}

export type SubjectDetailTab = 'all' | 'accounts' | 'events' | 'memories';

export interface SubjectDetailProps {
  subjectId: string;
  activeTab?: SubjectDetailTab;
  onOpenMemory?: () => void;
  onClearMemoryFilter?: () => void;
}

export function SubjectDetail({
  subjectId,
  activeTab = 'all',
  onOpenMemory,
  onClearMemoryFilter,
}: SubjectDetailProps) {
  const showAccounts = activeTab === 'all' || activeTab === 'accounts';
  const showEvents = activeTab === 'all' || activeTab === 'events';
  const showMemories = activeTab === 'all' || activeTab === 'memories';
  const accounts = useDetailSection(subjectId, 'accounts', showAccounts);
  const interactions = useDetailSection(subjectId, 'interactions', showEvents);
  const memories = useDetailSection(subjectId, 'memories', showMemories);

  const accountRows = accounts.page?.items ?? [];
  const interactionRows = interactions.page?.items ?? [];
  const memoryRows = memories.page?.items ?? [];
  const unverified = accountRows.filter(
    (account) => proofBadge(account.proof).label !== '已证明',
  ).length;

  return (
    <div
      className={activeTab === 'all' ? 'identity-detail' : 'identity-detail identity-detail--tabbed'}
      data-testid="subject-detail"
      data-active-tab={activeTab}
    >
      {showAccounts ? (
        <section className="identity-detail__section" aria-label="关联账号">
          <h3>
            关联账号
            {accountRows.length > 0 ? <span className="identity-detail__count">{accountRows.length}</span> : null}
          </h3>
          {accounts.page?.items.length === 0 ? <p className="page__hint">没有绑定账号</p> : null}
          {unverified > 0 && !accounts.loading ? (
            <p className="page__hint" data-testid="detail-unverified">
              {unverified} 个账号还没有验证，群里仍会保留原发言归属。
              如果其中有你的 QQ，请去<a href="/settings/account">我的身份</a>完成验证。
            </p>
          ) : null}
          {accountRows.map((account) => {
            const badge = proofBadge(account.proof);
            return (
              <p className="identity-detail__row" key={account.account_id}>
                <span className="merge-dialog__platform">{platformLabel(account.connector_instance)}</span>
                <code>{account.external_account_id}</code>
                <span className={badge.className}>{badge.label}</span>
                {account.revoked ? <span className="badge badge--muted">已解绑</span> : null}
                {account.source_name !== undefined && <small className="identity-detail__origin">
                  原档案「{account.source_name || '未命名'}」 · {account.connector_instance}
                  {account.receiver && account.instance
                    ? <> · {account.instance} · {account.revoked ? '原接收号' : '接收号'} {account.receiver}</>
                    : account.connector_instance.startsWith('onebot') && !account.revoked ? ' · 尚未核对接收路径' : null}
                </small>}
                {account.group_records?.map(row => (
                  <a className="link-button" key={row.group_id}
                    href={groupPath(row.window_id, row.group_id, account.account_id)}>
                    查看在群 {row.number} 的发言
                  </a>
                ))}
              </p>
            );
          })}
          <SectionStatus label="账号" {...accounts} hasMore={Boolean(accounts.page?.next_cursor)} />
        </section>
      ) : null}

      {showEvents ? (
        <section className="identity-detail__section" aria-label="近期关系事件">
          <h3>
            近期关系事件
            {interactionRows.length > 0 ? <span className="identity-detail__count">{interactionRows.length}</span> : null}
          </h3>
          {interactions.page?.access === 'full' ? <p className="page__hint">显示可追溯到本人未撤回私聊的关系事件。</p> : null}
          {interactions.page?.access === 'restricted' ? (
            <p className="page__hint">仅本人可查看关系事件。</p>
          ) : interactions.page?.items.length === 0 ? (
            <p className="page__hint">暂无可显示的关系事件。</p>
          ) : null}
          {interactionRows.map((event) => (
            <div className="identity-detail__row" key={event.event_id}>
              <span>{INTERACTION_LABELS[event.kind] ?? '互动记录'}</span>
              <span className="page__hint">{ORIGIN_LABELS[event.origin] ?? '来源未知'} · {dateLabel(event.occurred_at)}</span>
            </div>
          ))}
          <SectionStatus label="关系事件" {...interactions} hasMore={Boolean(interactions.page?.next_cursor)} />
        </section>
      ) : null}

      {showMemories ? (
        <section className="identity-detail__section" aria-label="可见记忆">
          <div className="identity-detail__section-head">
            <h3>
              {onClearMemoryFilter ? `自然人筛选：${memories.page?.subject_name || subjectId}` : '可见记忆'}
              {memoryRows.length > 0 ? <span className="identity-detail__count">{memoryRows.length}</span> : null}
            </h3>
            {onOpenMemory ? (
              <button
                type="button"
                className="btn btn--ghost identity-detail__memory-link"
                onClick={onOpenMemory}
                data-testid="subject-detail-open-memory"
              >
                在记忆页查看全部 →
              </button>
            ) : null}
          </div>
          {onClearMemoryFilter && <div>
            <p>仅列出明确归属此人的可见记忆，不按姓名或别名搜索正文。</p>
            <button type="button" className="btn" onClick={onClearMemoryFilter}>清除自然人筛选</button>{' '}
            <button type="button" className="btn" disabled={memories.loading} onClick={memories.refresh}>刷新相关记忆</button>
          </div>}
          {memories.page?.access === 'public' ? <p className="page__hint">仅显示公开记忆。</p> : null}
          {memories.page?.access === 'purging' ? (
            <p className="page__hint">记忆正在清理。</p>
          ) : memories.page?.items.length === 0 ? (
            <p className="page__hint">暂无可见记忆。</p>
          ) : null}
          {memoryRows.map((memory) => (
            <div className="identity-detail__memory" key={memory.memory_id}>
              <p>{memory.text}</p>
              <span className="page__hint">
                {memory.visibility === 'public' ? '公开' : '私聊'} · {dateLabel(memory.created_at)}
                {memory.valid_until ? ` · 有效期至 ${dateLabel(memory.valid_until)}` : ''}
              </span>
            </div>
          ))}
          <SectionStatus label="记忆" {...memories} hasMore={Boolean(memories.page?.next_cursor)} />
        </section>
      ) : null}
    </div>
  );
}
