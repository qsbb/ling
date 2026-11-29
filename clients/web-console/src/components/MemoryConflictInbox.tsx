import React, { useCallback, useEffect, useState } from 'react';
import { api } from '../api';
import { explainError, type ExplainedError } from '../errors';
import type {
  MemoryConflictCluster,
  MemoryConflictResolveAction,
  MemoryConflictResolveRequest,
  MemoryConflictResolveResponse,
  MemoryConflictsResponse,
} from '../types';
import '../memory-conflict-inbox.css';

const SLOT_LABELS: Record<string, string> = {
  name: '称呼',
  lives_in: '居住地',
  works_at: '工作/学习',
  birthday: '生日',
  health: '健康情况',
  likes: '喜好',
  dislikes: '反感',
  'likes/dislikes': '好恶对立',
};

const VISIBILITY_LABELS: Record<string, string> = {
  subject_private: '仅私聊',
  group_scope: '群内可见',
  public: '公开',
};

const ORIGIN_LABELS: Record<string, string> = {
  user_statement: '用户陈述',
  external_observation: '外部观察',
  model_inference: '模型推断',
};

function formatTime(iso: string | null | undefined): string {
  if (!iso) return '时间未知';
  const parsed = new Date(iso);
  if (Number.isNaN(parsed.getTime())) return iso;
  return parsed.toLocaleString('zh-CN', { hour12: false });
}

export interface MemoryConflictInboxProps {
  onLoad?: (signal?: AbortSignal) => Promise<MemoryConflictsResponse>;
  onResolve?: (body: MemoryConflictResolveRequest) => Promise<MemoryConflictResolveResponse>;
}

export function MemoryConflictInbox({
  onLoad = api.listMemoryConflicts,
  onResolve = api.resolveMemoryConflict,
}: MemoryConflictInboxProps = {}): React.ReactElement {
  const [clusters, setClusters] = useState<MemoryConflictCluster[]>([]);
  const [loading, setLoading] = useState(true);
  const [busyId, setBusyId] = useState<string | null>(null);
  const [error, setError] = useState<ExplainedError | null>(null);
  const [notice, setNotice] = useState<string | null>(null);

  const load = useCallback(async (signal?: AbortSignal) => {
    setLoading(true);
    setError(null);
    try {
      const response = await onLoad(signal);
      if (!signal?.aborted) {
        setClusters(response.conflicts);
      }
    } catch (err) {
      if (!signal?.aborted) {
        setError(explainError(err));
      }
    } finally {
      if (!signal?.aborted) {
        setLoading(false);
      }
    }
  }, [onLoad]);

  useEffect(() => {
    const controller = new AbortController();
    void load(controller.signal);
    return () => controller.abort();
  }, [load]);

  async function handleResolve(
    cluster: MemoryConflictCluster,
    action: MemoryConflictResolveAction,
    keepMemoryId?: string,
  ): Promise<void> {
    setBusyId(cluster.conflict_id);
    setError(null);
    setNotice(null);
    try {
      const res = await onResolve({
        action,
        target_memory_ids: cluster.items.map((item) => item.memory_id),
        keep_memory_id: keepMemoryId ?? null,
        reason:
          action === 'mark_historical'
            ? '用户在冲突收件箱标记为历史变更'
            : action === 'retract_all'
              ? '用户在冲突收件箱全部撤回'
              : '用户在冲突收件箱确认现行值',
      });
      setNotice(
        action === 'mark_historical'
          ? `已保留选定项并将另外 ${res.updated_count} 条归为历史。`
          : action === 'retract_all'
            ? `已撤回该组 ${res.updated_count} 条冲突记忆。`
            : `已保留选定项并撤回另外 ${res.updated_count} 条冲突记忆。`,
      );
      await load();
    } catch (err) {
      setError(explainError(err));
    } finally {
      setBusyId(null);
    }
  }

  return (
    <div className="mem-conflicts" data-testid="memory-conflict-inbox">
      <section className="panel mem-section">
        <div className="mem-conflicts__head">
          <h2>待确认冲突（{clusters.length}）</h2>
          <button
            type="button"
            className="btn mem-action"
            disabled={loading}
            data-testid="conflicts-refresh"
            onClick={() => void load()}
          >
            {loading ? '扫描中…' : '重新扫描'}
          </button>
        </div>

        {notice ? (
          <div className="mem-conflicts__notice" role="status" data-testid="conflicts-notice">
            {notice}
          </div>
        ) : null}

        {error ? (
          <div className="mem-conflicts__error" role="alert" data-testid="conflicts-error">
            <strong>{error.reason}</strong>
            {error.hint ? <p>{error.hint}</p> : null}
          </div>
        ) : null}

        {!loading && !error && clusters.length === 0 ? (
          <div className="mem-conflicts__empty" data-testid="conflicts-empty">
            当前没有待确认的记忆冲突。
          </div>
        ) : null}

        <div className="mem-conflicts__list">
          {clusters.map((cluster) => {
            const busy = busyId === cluster.conflict_id;
            return (
              <article
                key={cluster.conflict_id}
                className="mem-conflicts__cluster"
                data-testid={`conflict-cluster-${cluster.conflict_id}`}
              >
                <header className="mem-conflicts__cluster-head">
                  <div className="mem-conflicts__cluster-title">
                    <strong>{SLOT_LABELS[cluster.slot] ?? cluster.slot}</strong>
                    <span className="mem-conflicts__pill">
                      {cluster.kind === 'opposite_preference' ? '好恶矛盾' : '单值冲突'}
                    </span>
                    <span className="mem-conflicts__pill">
                      {VISIBILITY_LABELS[cluster.visibility] ?? cluster.visibility}
                    </span>
                  </div>
                  <button
                    type="button"
                    className="btn mem-action mem-action--danger"
                    disabled={busy}
                    data-testid={`conflict-retract-all-${cluster.conflict_id}`}
                    onClick={() => void handleResolve(cluster, 'retract_all')}
                  >
                    全部撤回
                  </button>
                </header>

                <div className="mem-conflicts__grid">
                  {cluster.items.map((item) => (
                    <div key={item.memory_id} className="mem-conflicts__card">
                      <p className="mem-conflicts__text">{item.text}</p>
                      <div className="mem-conflicts__meta">
                        <span>{ORIGIN_LABELS[item.origin] ?? item.origin}</span>
                        <span>置信 {Math.round(item.confidence * 100)}%</span>
                        <span>{formatTime(item.created_at)}</span>
                      </div>
                      <div className="mem-conflicts__actions">
                        <button
                          type="button"
                          className="btn btn--primary mem-action"
                          disabled={busy}
                          data-testid={`conflict-keep-${item.memory_id}`}
                          onClick={() => void handleResolve(cluster, 'keep_one', item.memory_id)}
                        >
                          保留此条
                        </button>
                        {cluster.kind === 'single_value_slot' ? (
                          <button
                            type="button"
                            className="btn mem-action"
                            disabled={busy}
                            data-testid={`conflict-history-${item.memory_id}`}
                            onClick={() => void handleResolve(cluster, 'mark_historical', item.memory_id)}
                          >
                            保留此条，其余标为历史
                          </button>
                        ) : null}
                      </div>
                    </div>
                  ))}
                </div>
              </article>
            );
          })}
        </div>
      </section>
    </div>
  );
}
