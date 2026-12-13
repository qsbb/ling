import React, { useCallback, useEffect, useRef, useState } from 'react';
import { api } from '../api';
import { explainError, type ExplainedError } from '../errors';
import { formatDateTime } from '../format';
import { MEMORY_SCOPE_VISIBILITY } from '../memory/memoryHelpers';
import { ORIGIN_LABELS } from '../shared/labels';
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

function formatTime(iso: string | null | undefined): string {
  if (!iso) return '时间未知';
  return formatDateTime(iso) || iso;
}

export interface MemoryConflictInboxProps {
  onLoad?: (signal?: AbortSignal) => Promise<MemoryConflictsResponse>;
  onResolve?: (body: MemoryConflictResolveRequest) => Promise<MemoryConflictResolveResponse>;
}

type Resolution = {
  cluster: MemoryConflictCluster;
  action: MemoryConflictResolveAction;
  keepMemoryId?: string;
};

function ConfirmResolution({ value, cancel, confirm }: {
  value: Resolution;
  cancel: () => void;
  confirm: () => void;
}) {
  const dialog = useRef<HTMLDialogElement>(null);
  const { cluster, action, keepMemoryId } = value;
  const keep = cluster.items.find(item => item.memory_id === keepMemoryId);
  const total = cluster.items.length;
  const historical = action === 'mark_historical';
  const effect = historical
    ? `另外 ${total - 1} 条将标为历史，不再作为现行记忆。`
    : action === 'keep_one'
      ? `另外 ${total - 1} 条将被撤回，不再参与召回。`
      : `这组 ${total} 条记忆将全部撤回，不再参与召回。`;
  useEffect(() => {
    const node = dialog.current!;
    if (node.showModal) node.showModal();
    else node.open = true;
    return () => node.close?.();
  }, []);

  return (
    <dialog ref={dialog} className="mem-conflicts__confirm" aria-labelledby="conflict-confirm-title"
      onCancel={cancel}>
      <h3 id="conflict-confirm-title">{keep ? '保留此条' : '全部撤回'} · {SLOT_LABELS[cluster.slot] ?? cluster.slot}</h3>
      {keep && <p className="mem-conflicts__text">{keep.text}</p>}
      <p>{effect}</p>
      <div className="mem-conflicts__actions">
        <button type="button" className="btn mem-action" onClick={cancel}>取消</button>
        <button type="button" className={`btn mem-action ${historical ? 'btn--primary' : 'mem-action--danger'}`}
          onClick={confirm}>{historical ? '确认标为历史' : '确认撤回'}</button>
      </div>
    </dialog>
  );
}

export function MemoryConflictInbox({
  onLoad = api.listMemoryConflicts,
  onResolve = api.resolveMemoryConflict,
}: MemoryConflictInboxProps = {}): React.ReactElement {
  const [clusters, setClusters] = useState<MemoryConflictCluster[]>([]);
  const [loading, setLoading] = useState(true);
  const [pending, setPending] = useState<Resolution | null>(null);
  const [saving, setSaving] = useState(false);
  const busy = loading || saving || pending !== null;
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

  async function handleResolve({ cluster, action, keepMemoryId }: Resolution): Promise<void> {
    setPending(null);
    setSaving(true);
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
      setSaving(false);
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
            disabled={busy}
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
                      {MEMORY_SCOPE_VISIBILITY[cluster.visibility] ?? cluster.visibility}
                    </span>
                  </div>
                  <button
                    type="button"
                    className="btn mem-action mem-action--danger"
                    disabled={busy}
                    data-testid={`conflict-retract-all-${cluster.conflict_id}`}
                    onClick={() => setPending({ cluster, action: 'retract_all' })}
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
                          onClick={() => setPending({ cluster, action: 'keep_one', keepMemoryId: item.memory_id })}
                        >
                          保留此条，撤回其余
                        </button>
                        {cluster.kind === 'single_value_slot' ? (
                          <button
                            type="button"
                            className="btn mem-action"
                            disabled={busy}
                            data-testid={`conflict-history-${item.memory_id}`}
                            onClick={() => setPending({ cluster, action: 'mark_historical', keepMemoryId: item.memory_id })}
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
      {pending && <ConfirmResolution value={pending} cancel={() => setPending(null)}
        confirm={() => void handleResolve(pending)} />}
    </div>
  );
}
