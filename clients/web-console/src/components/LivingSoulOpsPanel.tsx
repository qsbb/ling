import React, { useCallback, useEffect, useState } from 'react';
import { ApiError, api } from '../api';
import { explainError, type ExplainedError } from '../errors';
import { draftStatus, pastWords, sourceLabel } from '../living-evidence';
import type {
  LivingStateResponse,
  LivingStrataResponse,
  OpenLoopRecord,
  SelfCanonRecord,
  UnsentDraftRecord,
} from '../types';

const CANON_CATEGORY_LABELS: Record<SelfCanonRecord['category'], string> = {
  meal: '吃了什么',
  activity: '做了什么',
  preference: '喜好',
  plan: '打算',
  experience: '经历',
};

const CANON_SOURCE_LABELS: Record<SelfCanonRecord['source'], string> = {
  reply: '聊天里说的',
  agenda: '日程',
  diary: '日记',
};

const STANCE_LABELS: Record<string, string> = {
  new: '初识客气',
  familiar: '熟络自然',
  close: '默契松弛',
  deep_trust: '深度信任',
};

export function LivingSoulOpsPanel(): React.ReactElement {
  const [loops, setLoops] = useState<OpenLoopRecord[]>([]);
  const [strata, setStrata] = useState<LivingStrataResponse | null>(null);
  const [state, setState] = useState<LivingStateResponse | null>(null);
  const [unsent, setUnsent] = useState<UnsentDraftRecord[]>([]);
  const [canon, setCanon] = useState<SelfCanonRecord[]>([]);
  const [loading, setLoading] = useState(true);
  const [error, setError] = useState<ExplainedError | null>(null);
  const [resolvingId, setResolvingId] = useState<string | null>(null);

  const load = useCallback(async (signal?: AbortSignal) => {
    setLoading(true);
    setError(null);
    setCanon([]);
    const results = await Promise.allSettled([
      api.livingOpenLoops(signal),
      api.livingStrata(signal),
      api.livingState(signal),
      api.livingUnsentDrafts(signal),
      api.livingSelfCanon(signal),
    ]);
    if (signal?.aborted) return;

    const [l, st, ls, ud, sc] = results;
    if (l.status === 'fulfilled') setLoops(l.value.loops);
    if (st.status === 'fulfilled') setStrata(st.value);
    if (ls.status === 'fulfilled') setState(ls.value);
    if (ud.status === 'fulfilled') setUnsent(ud.value.drafts);
    setCanon(sc.status === 'fulfilled' ? sc.value.entries : []);

    const firstRejected = results.find(
      (result): result is PromiseRejectedResult => result.status === 'rejected',
    );
    if (
      firstRejected &&
      results.every((result) => result.status === 'rejected') &&
      !(firstRejected.reason instanceof ApiError && [403, 404, 405].includes(firstRejected.reason.status))
    ) {
      setError(explainError(firstRejected.reason));
    }
    setLoading(false);
  }, []);

  useEffect(() => {
    const controller = new AbortController();
    void load(controller.signal);
    return () => controller.abort();
  }, [load]);

  async function handleResolve(loopId: string): Promise<void> {
    if (resolvingId) return;
    setResolvingId(loopId);
    setError(null);
    try {
      await api.resolveOpenLoop(loopId);
      setLoops((prev) => prev.map((x) => (x.loop_id === loopId ? { ...x, state: 'resolved' } : x)));
    } catch (cause) {
      setError(explainError(cause));
    } finally {
      setResolvingId(null);
    }
  }

  return (
    <div className="mem-content" data-testid="living-soul-ops-panel">
      {loading ? (
        <p className="page__hint" role="status">正在读取动态自我状态…</p>
      ) : null}

      {error ? (
        <div className="kb__error" role="alert">
          <strong>{error.reason}</strong>
          {error.hint ? <p>{error.hint}</p> : null}
          <button type="button" className="button button--small" onClick={() => void load()}>
            重试
          </button>
        </div>
      ) : null}

      {state ? (
        <section className="panel mem-section">
          <h2>动态自我状态（情绪惯性与社交电量）</h2>
          <div className="mem-debug__funnel world-section__list">
            <div className="mem-debug__metric-group">
              <div className="mem-debug__metric-title">情绪与电量</div>
              <div className="mem-debug__metric-row">
                <span>心情（{sourceLabel(state.mood_source)}） <strong>{state.mood_label || '—'}</strong></span>
                <span>效价 <strong>{state.valence.toFixed(2)}</strong></span>
                <span>社交电量（{sourceLabel(state.battery_source)}） <strong>{Math.round(state.social_battery * 100)}%</strong></span>
              </div>
            </div>
            <div className="mem-debug__metric-group">
              <div className="mem-debug__metric-title">近期沉迷与关系阶段</div>
              <div className="mem-debug__metric-row">
                <span>关系 <strong>{strata ? STANCE_LABELS[strata.stance] ?? strata.stance : '—'}</strong></span>
                <span>
                  沉迷{' '}
                  <strong>
                    {state.current_obsessions.length > 0
                      ? state.current_obsessions.map((o) => o.topic).join(' / ')
                      : '暂无'}
                  </strong>
                </span>
              </div>
            </div>
          </div>
        </section>
      ) : null}

      <section className="panel mem-section">
        <h2>未竟牵挂与多日生活弧线（{loops.filter((l) => l.state === 'open' || l.state === 'mentioned').length}）</h2>
        {loops.length === 0 ? (
          <p className="panel__note">暂无活跃牵挂线头或角色多日弧线。</p>
        ) : (
          <ul className="mem-core-list world-section__list">
            {loops.map((loop) => (
              <li key={loop.loop_id} className="mem-core-item">
                <div className="mem-core-item__head">
                  <span className="mem-core-item__label">{loop.title}</span>
                  <span className="mem-core-item__meta">
                    {loop.owner === 'actor' ? '角色多日弧线' : '用户牵挂'} · {loop.state} · 已提 {loop.mention_count} 次
                  </span>
                </div>
                {loop.context_note ? <p className="mem-core-item__text">{loop.context_note}</p> : null}
                {(loop.state === 'open' || loop.state === 'mentioned') ? (
                  <div className="mem-core-item__actions">
                    <button
                      type="button"
                      className="btn mem-action"
                      disabled={resolvingId !== null}
                      onClick={() => void handleResolve(loop.loop_id)}
                    >
                      {resolvingId === loop.loop_id ? '处理中…' : '标记闭合'}
                    </button>
                  </div>
                ) : null}
              </li>
            ))}
          </ul>
        )}
      </section>

      {strata && (strata.shared_symbols.length > 0 || strata.milestones.length > 0) ? (
        <section className="panel mem-section">
          <h2>专属暗梗与关系里程碑</h2>
          <ul className="mem-core-list world-section__list">
            {strata.shared_symbols.map((sym) => (
              <li key={sym.symbol_id} className="mem-core-item">
                <div className="mem-core-item__head">
                  <span className="mem-core-item__label">暗梗 · {sym.phrase}</span>
                  <span className="mem-core-item__meta">共鸣 {sym.hit_count} 次</span>
                </div>
                <p className="mem-core-item__text">{sym.meaning}</p>
              </li>
            ))}
            {strata.milestones.map((ms) => (
              <li key={ms.milestone_id} className="mem-core-item">
                <div className="mem-core-item__head">
                  <span className="mem-core-item__label">里程碑 · {ms.title}</span>
                  <span className="mem-core-item__meta">{ms.date}</span>
                </div>
                <p className="mem-core-item__text">{ms.summary}</p>
              </li>
            ))}
          </ul>
        </section>
      ) : null}

      {canon.length > 0 ? (
        <section className="panel mem-section" data-testid="living-self-canon">
          <h2>她说过的自己（{canon.length}）</h2>
          <ul className="mem-core-list world-section__list">
            {canon.map((entry) => (
              <li key={entry.entry_id} className="mem-core-item">
                <div className="mem-core-item__head">
                  <span className="mem-core-item__label">{CANON_CATEGORY_LABELS[entry.category] ?? entry.category}</span>
                  <span className="mem-core-item__meta">
                    {CANON_SOURCE_LABELS[entry.source] ?? entry.source}
                    {entry.visibility === 'subject_private' ? ' · 仅私聊' : ''}
                  </span>
                </div>
                <p className="mem-core-item__text">{pastWords(entry).text}</p>
                <span className="mem-core-item__meta">{pastWords(entry).source}</span>
              </li>
            ))}
          </ul>
        </section>
      ) : null}

      {unsent.length > 0 ? (
        <section className="panel mem-section">
          <h2>私聊草稿</h2>
          <ul className="mem-core-list world-section__list">
            {unsent.map((d) => (
              <li key={d.draft_id} className="mem-core-item">
                <div className="mem-core-item__head">
                  <span className="mem-core-item__label">{draftStatus(d)}</span>
                  <span className="mem-core-item__meta">{d.reason_unsent}</span>
                </div>
                <p className="mem-core-item__text">{d.text}</p>
              </li>
            ))}
          </ul>
        </section>
      ) : null}
    </div>
  );
}
