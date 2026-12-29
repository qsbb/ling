import React, { useEffect, useRef, useState } from 'react';
import { api } from '../api';
import { explainError, type ExplainedError } from '../errors';
import { MEMORY_SCOPE_VISIBILITY } from '../memory/memoryHelpers';
import { ORIGIN_LABELS } from '../shared/labels';
import type {
  MemoryRecallDebugResponse,
  MemoryRecallAccess,
  MemoryRecallDebugScope,
  RecallDebugHit,
} from '../types';
import '../memory-recall-debug.css';
import { ArchiveWindowSelect } from './memory/ArchiveWindowSelect';

const LIMIT_CHOICES = [4, 8, 12, 20] as const;

const USAGE_META: Record<string, { label: string; tone: string }> = {
  mention: { label: '直接提及', tone: 'strong' },
  episode: { label: '曾经聊过', tone: 'episode' },
  gist: { label: '经历大意', tone: 'episode' },
  recent: { label: '近况', tone: 'episode' },
  tone: { label: '语气底色', tone: 'soft' },
  uncertain: { label: '模糊印象', tone: 'muted' },
  conflict: { label: '存在冲突', tone: 'warn' },
  history: { label: '历史情况', tone: 'history' },
  shared: { label: '群共同约定', tone: 'episode' },
};

const ORIGIN_TEXT: Record<string, string> = {
  ...ORIGIN_LABELS,
  derived_summary: '整理摘要',
};

const SKIPPED_TEXT: Record<string, string> = {
  low_information_greeting: '简短寒暄或低信息应答，对话轮次会自动跳过记忆召回',
};

function formatSignal(value: number | null | undefined, digits = 2): string | null {
  if (typeof value !== 'number' || !Number.isFinite(value)) return null;
  return value.toFixed(digits);
}

function groupHitsByUsage(hits: RecallDebugHit[]): Array<{ usage: string; items: RecallDebugHit[] }> {
  const order = ['mention', 'conflict', 'recent', 'gist', 'episode', 'tone', 'uncertain', 'history', 'shared'];
  const buckets = new Map<string, RecallDebugHit[]>();
  for (const hit of hits) {
    const key = hit.usage || 'other';
    const list = buckets.get(key);
    if (list) list.push(hit);
    else buckets.set(key, [hit]);
  }
  const result: Array<{ usage: string; items: RecallDebugHit[] }> = [];
  for (const key of order) {
    const items = buckets.get(key);
    if (items && items.length > 0) {
      result.push({ usage: key, items });
      buckets.delete(key);
    }
  }
  for (const [usage, items] of buckets.entries()) {
    if (items.length > 0) result.push({ usage, items });
  }
  return result;
}

export interface MemoryRecallDebuggerProps {
  onRun?: (
    body: { query: string; scope: MemoryRecallDebugScope; include_history: boolean; limit: number; window_id?: string },
    signal?: AbortSignal,
  ) => Promise<MemoryRecallDebugResponse>;
}

const HISTORY_LABELS: Record<string, string> = {
  disabled: '当前设置已关闭群共同约定补查。',
  mismatch: '群或接收号已变化，不能核对其他接入的原件。',
  no_sources: '平台没有提供仍然有效的群原件。',
  unavailable: '平台暂时无法证明原件对当前全群可见。',
};

function AccessExplanation({ access, hits }: { access?: MemoryRecallAccess; hits: number }) {
  if (!access) return null;
  const details = () => {
    if (access.state === 'clearing') return '记忆正在清理，完成前暂停检索。';
    if (access.state === 'isolated') return '隔离模式已关闭长期记忆读取。';
    if (access.state === 'group') {
      return access.history === 'verified'
        ? <span>已核验全群可读的原件 <strong>{access.originals}</strong> 条{access.other_routes
          ? <>，其中 <strong>{access.other_originals}</strong> 条来自其他 {access.other_routes} 个接入。</>
          : '，全部来自当前接入。'}</span>
        : <span>{HISTORY_LABELS[access.history ?? ''] ?? '缺少全群可读的证明。'}本次不引用其他接入的原件。</span>;
    }
    if (access.state === 'private') {
      const counts = access.imports;
      return <>
        <span>{access.mode === 'per_window' ? '按窗口隔离' : !access.cross_device ? '未开启跨端读取'
          : access.directions === null ? '沿用原跨端设置' : `已接续 ${access.directions} 个来源`}</span>
        <span>本人有效期内的导入资料共 <strong>{counts.total}</strong> 条。本窗可用 <strong>{counts.in_scope}</strong> 条，含明确陈述 {counts.statements} 条。</span>
        {!!counts.proof_missing && <span>原证明失效或不完整 {counts.proof_missing} 条，可在「我的身份」复核。</span>}
        {!!counts.not_shared && <span>未向此窗口开放 {counts.not_shared} 条，可在「权限与隐私」核对接续方向和批次。</span>}
        {counts.in_scope > 0 && hits === 0 && <span>有可用资料，本次检索未选中。</span>}
      </>;
    }
  };
  return <div className="mem-debug__access" data-testid="recall-debug-access">
    <strong>当前窗口可用范围</strong>
    <div>{details()}</div>
  </div>;
}

export function MemoryRecallDebugger({
  onRun = api.debugMemoryRecall,
}: MemoryRecallDebuggerProps = {}): React.ReactElement {
  const [query, setQuery] = useState('');
  const [scope, setScope] = useState<MemoryRecallDebugScope>('private');
  const [windowId, setWindowId] = useState('');
  const [groupId, setGroupId] = useState('');
  const [access, setAccess] = useState<Awaited<ReturnType<typeof api.recallWindows>>>();
  const [windowsError, setWindowsError] = useState('');
  const [includeHistory, setIncludeHistory] = useState(false);
  const [limit, setLimit] = useState<number>(8);
  const [loading, setLoading] = useState(false);
  const [error, setError] = useState<ExplainedError | null>(null);
  const [result, setResult] = useState<MemoryRecallDebugResponse | null>(null);
  const abortRef = useRef<AbortController | null>(null);

  useEffect(() => {
    const load = new AbortController();
    void api.recallWindows(load.signal).then(info => {
      if (load.signal.aborted) return;
      setAccess(info);
      if (!abortRef.current) {
        if (info.windows.length === 1) setWindowId(info.windows[0]!.id);
        if (info.groups?.length === 1) setGroupId(info.groups[0]!.id);
      }
    }).catch(err => {
      if (!load.signal.aborted) setWindowsError(explainError(err).reason);
    });
    return () => { load.abort(); abortRef.current?.abort(); };
  }, []);

  const isGroup = scope === 'group';
  const target = isGroup ? groupId : windowId;
  const windows = ((isGroup ? access?.groups : access?.windows) ?? []).map(item => ({
    ...item,
    title: [item.receiver ? '接收号 ' + item.receiver : '', item.instance,
      item.title || (isGroup ? '未命名群聊' : '未命名私聊')].filter(Boolean).join(' · '),
  }));

  function resetResult() {
    abortRef.current?.abort();
    setResult(null);
    setError(null);
    setLoading(false);
  }

  async function handleSubmit(event: React.FormEvent): Promise<void> {
    event.preventDefault();
    const trimmed = query.trim();
    if (!trimmed) return;
    abortRef.current?.abort();
    const controller = new AbortController();
    abortRef.current = controller;
    setLoading(true);
    setResult(null);
    setError(null);
    try {
      const response = await onRun(
        { query: trimmed, scope, include_history: includeHistory, limit,
          ...(target ? { window_id: target } : {}) },
        controller.signal,
      );
      if (!controller.signal.aborted) {
        setResult(response);
      }
    } catch (err) {
      if (!controller.signal.aborted) {
        setError(explainError(err));
      }
    } finally {
      if (!controller.signal.aborted) {
        setLoading(false);
      }
    }
  }

  const grouped = result ? groupHitsByUsage(result.hits) : [];
  const diag = result?.diagnostics;
  const gists = result?.hits.filter(hit => hit.kind === 'gist') ?? [];
  const showGists = gists.length > 0 || !!diag?.gist_candidates || !!diag?.recent_candidates
    || (!!windowId && result?.scope === 'private' && access?.gist_mode === 'active');

  return (
    <div className="mem-debug" data-testid="memory-recall-debugger">
      <section className="panel mem-section mem-debug__form-panel">
        <form className="mem-debug__form" onSubmit={(e) => void handleSubmit(e)}>
          <div className="mem-debug__input-row">
            <input
              type="text"
              className="mem-debug__query"
              value={query}
              maxLength={500}
              placeholder="输入一句模拟消息，查看会想起哪些记忆与参考内容…"
              aria-label="模拟召回消息"
              data-testid="recall-debug-query"
              onChange={(e) => { resetResult(); setQuery(e.target.value); }}
            />
            <button
              type="submit"
              className="btn btn--primary mem-action"
              disabled={loading || !query.trim()}
              data-testid="recall-debug-submit"
            >
              {loading ? '检索中…' : '透视召回'}
            </button>
          </div>

          <div className="mem-debug__controls">
            <div className="mem-debug__segmented" role="group" aria-label="模拟场景">
              <button
                type="button"
                className={`mem-debug__seg-btn${scope === 'private' ? ' mem-debug__seg-btn--active' : ''}`}
                aria-pressed={scope === 'private'}
                data-testid="recall-debug-scope-private"
                onClick={() => { resetResult(); setScope('private'); }}
              >
                私聊视角
              </button>
              <button
                type="button"
                className={`mem-debug__seg-btn${scope === 'group' ? ' mem-debug__seg-btn--active' : ''}`}
                aria-pressed={scope === 'group'}
                data-testid="recall-debug-scope-group"
                onClick={() => { resetResult(); setScope('group'); }}
              >
                群聊隔离
              </button>
            </div>

            <label className="mem-debug__check">
              <input
                type="checkbox"
                checked={includeHistory}
                data-testid="recall-debug-history"
                onChange={(e) => { resetResult(); setIncludeHistory(e.target.checked); }}
              />
              <span>包含历史事实</span>
            </label>

            <label className="mem-field mem-field--inline">
              <span>上限</span>
              <select
                value={limit}
                data-testid="recall-debug-limit"
                onChange={(e) => { resetResult(); setLimit(Number(e.target.value)); }}
              >
                {LIMIT_CHOICES.map((n) => (
                  <option key={n} value={n}>{n} 条</option>
                ))}
              </select>
            </label>
          </div>
          {access && windows.length > 0 ? (
            <div className="mem-debug__window">
              <ArchiveWindowSelect windows={windows} value={target}
                label={isGroup ? '模拟群聊接入' : '模拟私聊窗口'}
                empty={isGroup ? '汇总查档，不指定群' : '汇总查看，不含经历大意'}
                onChange={id => { resetResult(); if (isGroup) setGroupId(id); else setWindowId(id); }} />
              {target && <small className="mem-debug__target">{windows.find(w => w.id === target)?.title}</small>}
              <small>{!target ? '汇总仅供本人查档。选择实际窗口才能核对会话可用范围。'
                : !access.budget ? '每轮记忆上限为零，此窗口不会自动带入记忆。'
                  : isGroup ? '按本群的当前接收号核对其他接入的原件。'
                    : access.gist_mode !== 'active' ? '学习设置尚未启用经历大意在对话中的使用。'
                      : `按窗口权限检索，每轮最多带入 ${access.budget} 条。实际回复还会结合近期对话去重和取舍。`}</small>
            </div>
          ) : (windowsError || access) ? <small>暂无可模拟的{isGroup ? '群接入' : '私聊窗口'}，仅汇总查档。{windowsError}</small> : null}
        </form>

        {error ? (
          <div className="mem-debug__error" role="alert" data-testid="recall-debug-error">
            <strong>{error.reason}</strong>
            {error.hint ? <p>{error.hint}</p> : null}
          </div>
        ) : null}
      </section>

      {result && diag ? (
        <>
          <section className="panel mem-section mem-debug__summary" data-testid="recall-debug-diagnostics">
            <div className="mem-debug__status-bar">
              <span className="mem-debug__pill mem-debug__pill--strategy">{result.strategy}</span>
              <span className="mem-debug__pill">{result.scope === 'group' ? '群聊隔离' : '私聊视角'}</span>
              {result.history_mode ? (
                <span className="mem-debug__pill mem-debug__pill--history">历史回溯已开启</span>
              ) : null}
              <span className="mem-debug__pill mem-debug__pill--readonly">仅模拟测试，不会影响记忆</span>
            </div>

            <AccessExplanation {...(result.access && { access: result.access })} hits={result.hits.length} />
            <p className="mem-debug__explain">{target
              ? '本次只模拟检索。要核对某次回复实际带入的记忆，请查看该条回复的提示词快照。'
              : '汇总查档未核对具体会话的可用范围。'}</p>

            {result.skipped_reason ? (
              <div className="mem-debug__notice" data-testid="recall-debug-skipped">
                {SKIPPED_TEXT[result.skipped_reason] ?? `跳过原因：${result.skipped_reason}`}
              </div>
            ) : null}

            <div className="mem-debug__funnel">
              <div className="mem-debug__metric-group">
                <div className="mem-debug__metric-title">记忆候选召回</div>
                <div className="mem-debug__metric-row">
                  <span>最近 <strong>{diag.assertion_paths.recent}</strong></span>
                  <span>热度 <strong>{diag.assertion_paths.hot}</strong></span>
                  <span>词法 <strong>{diag.assertion_paths.keyword}</strong></span>
                  <span>实体 <strong>{diag.assertion_paths.entity}</strong></span>
                  <span className="mem-debug__metric-total">去重入池 <strong>{diag.assertion_paths.union_total}</strong></span>
                </div>
              </div>

              <div className="mem-debug__metric-group">
                <div className="mem-debug__metric-title">经历与近况</div>
                <div className="mem-debug__metric-row">
                  {showGists && <>
                    {diag.gist_candidates !== undefined && <span>大意候选 <strong>{diag.gist_candidates}</strong></span>}
                    <span>选中大意 <strong>{gists.length}</strong></span>
                    {gists.length > 0 && gists.every(hit => hit.has_archive !== undefined) &&
                      <span>其中含导入 <strong>{gists.filter(hit => hit.has_archive).length}</strong></span>}
                    {!!diag.recent_candidates && <span>近况候选 <strong>{diag.recent_candidates}</strong></span>}
                  </>}
                  {(!showGists || diag.episode_fetched > 0) && <>
                    <span>原话初选 <strong>{diag.episode_fetched}</strong></span>
                    <span>原话去重 <strong>{diag.episode_deduped}</strong></span>
                  </>}
                </div>
              </div>

              <div className="mem-debug__metric-group">
                <div className="mem-debug__metric-title">过滤与裁剪</div>
                <div className="mem-debug__metric-row">
                  <span>范围与时效过滤 <strong>{diag.filtered_out}</strong></span>
                  <span>相关度过滤 <strong>{diag.absolute_gate_rejected}</strong></span>
                  <span>阈值过滤 <strong>{diag.relative_floor_rejected}</strong></span>
                  <span>条数限制裁剪 <strong>{diag.budget_truncated}</strong></span>
                </div>
              </div>
            </div>
          </section>

          <section className="panel mem-section mem-debug__hits" data-testid="recall-debug-hits">
            <header className="mem-debug__section-head">
              <h2>召回结果（{result.hits.length}）</h2>
            </header>

            {result.hits.length === 0 ? (
              <div className="mem-debug__empty" data-testid="recall-debug-zero">
                {result.strategy === 'purge_pending'
                  ? '记忆正在清理中，暂时不会召回任何记录。'
                  : '本轮没有召回任何记忆（均未达到可见范围、时效或相关度要求）。'}
              </div>
            ) : (
              <div className="mem-debug__groups">
                {grouped.map(({ usage, items }) => {
                  const meta = USAGE_META[usage] ?? { label: usage, tone: 'muted' };
                  return (
                    <div key={usage} className="mem-debug__group">
                      <div className={`mem-debug__group-label mem-debug__group-label--${meta.tone}`}>
                        {meta.label} · {items.length}
                      </div>
                      <ul className="mem-debug__list">
                        {items.map((hit) => {
                          const bm25 = formatSignal(hit.raw_signals?.bm25);
                          const cosine = formatSignal(hit.raw_signals?.cosine, 3);
                          const rerank = formatSignal(hit.raw_signals?.rerank, 3);
                          return (
                            <li key={hit.memory_id} className="mem-debug__card">
                              <p className="mem-debug__card-text">{hit.text}</p>
                              <div className="mem-debug__card-meta">
                                {hit.has_archive && <span>含导入摘要</span>}
                                {hit.kind !== 'gist' && hit.kind !== 'recent' &&
                                  <span>{hit.kind === 'episode' ? '情节' : '断言'}</span>}
                                <span>{ORIGIN_TEXT[hit.origin] ?? hit.origin}</span>
                                <span>{MEMORY_SCOPE_VISIBILITY[hit.visibility] ?? hit.visibility}</span>
                                <span>置信 {Math.round(hit.confidence * 100)}%</span>
                                <span>综合分 {hit.score.toFixed(4)}</span>
                              </div>
                              <div className="mem-debug__signals">
                                {bm25 !== null ? <span className="mem-debug__sig">BM25 {bm25}</span> : null}
                                {cosine !== null ? <span className="mem-debug__sig">Cosine {cosine}</span> : null}
                                {rerank !== null ? <span className="mem-debug__sig">Rerank {rerank}</span> : null}
                                {hit.raw_signals?.entity_hit ? (
                                  <span className="mem-debug__sig mem-debug__sig--hit">实体命中</span>
                                ) : null}
                              </div>
                            </li>
                          );
                        })}
                      </ul>
                    </div>
                  );
                })}
              </div>
            )}
          </section>

          {result.rendered_evidence ? (
            <section className="panel mem-section mem-debug__preview" data-testid="recall-debug-rendered">
              <header className="mem-debug__section-head">
                <h2>召回参考预览</h2>
              </header>
              <pre className="mem-debug__pre">{result.rendered_evidence}</pre>
            </section>
          ) : null}
        </>
      ) : null}
    </div>
  );
}
