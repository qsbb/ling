import { useEffect, useRef, useState } from 'react';
import { api, ApiError } from '../../api';
import { formatSessionTime } from '../../format';
import { navigate, routePath } from '../../route';
import type { ReflectionNode, ReflectionRevision, ReflectionScope, RelationshipReflection } from '../../types';
import { RefreshIcon } from '../Icons';

const REASONS = { exchange: '相处后', reread: '回看后', clear: '已清空' };
const CHANNELS: Record<string, string> = { web: 'Web', onebot: 'OneBot', qqbot: 'QQ 官方机器人' };

function scopeTitle(scope: ReflectionScope) {
  const channel = CHANNELS[scope.channel] ?? scope.channel;
  return [channel, scope.window_title || scope.window_id].filter(Boolean).join(' · ');
}

// 不根据姓名、群名或平台身份推断关联。没有主体编号时只展示该窗口。
function collectScopes(scopes: ReflectionScope[]) {
  const groups = new Map<string, ReflectionScope[]>();
  for (const scope of scopes) {
    const key = scope.subject_id ? `${scope.kind}:${scope.subject_id}` : `scope:${scope.scope_id}`;
    const windows = groups.get(key) ?? [];
    windows.push(scope);
    groups.set(key, windows);
  }
  return Array.from(groups.values());
}

function ViewNodes({ nodes }: { nodes: ReflectionNode[] }) {
  return (
    <ul className="reflection-tree">
      {nodes.map((node, index) => (
        <li key={index}>
          {node.name && <strong>{node.name}</strong>}
          {node.meaning && <p className="reflection-note"><span>她的定义</span>{node.meaning}</p>}
          {node.view && <p>{node.view}</p>}
          {node.uncertainty && <p className="reflection-note"><span>还不确定</span>{node.uncertainty}</p>}
          {!node.view && !node.meaning && !node.uncertainty && node.text && <p>{node.text}</p>}
          {node.children.length > 0 && <ViewNodes nodes={node.children} />}
        </li>
      ))}
    </ul>
  );
}

function Understanding({ version }: { version: ReflectionRevision }) {
  const start = version.starting_point;
  return <>
    {start && (
      <div className="reflection-start">
        <div className="reflection-origin">
          <strong>手动填写的起点</strong>
          {start.relationship && <p><span>关系背景</span>{start.relationship}</p>}
          {start.impression && <p><span>最初的印象</span>{start.impression}</p>}
        </div>
        <div>
          <strong>后来她的理解</strong>
          <ViewNodes nodes={start.nodes} />
          {start.change && <p className="reflection-note"><span>改观的缘由</span>{start.change}</p>}
        </div>
      </div>
    )}
    {start && version.nodes.length > 0 && <strong>单凭相处形成的看法</strong>}
    {version.nodes.length > 0 && <ViewNodes nodes={version.nodes} />}
    {version.change && <p className="reflection-note"><span>改观的缘由</span>{version.change}</p>}
  </>;
}

function ReadError({ message, onRetry }: { message: string; onRetry: () => void }) {
  return (
    <div role="alert" className="banner banner--error">
      <span>{message}</span>
      <button type="button" className="btn" onClick={onRetry}>重新读取</button>
    </div>
  );
}

function problem(cause: unknown) {
  if (cause instanceof ApiError) {
    if (cause.status === 409) return '看法已更新，请重新读取后再操作。';
    if (cause.status === 403 || cause.status === 404) return '这份看法已不可用，或当前账号无权查看。';
  }
  return '未能确认最新状态，请重新读取。';
}

type Action = { kind: 'forget'; messageId: string } | { kind: 'clear' };

function RevisionContent({ scope, version, earlier, canClear, onDelete }: {
  scope: ReflectionScope;
  version: ReflectionRevision;
  earlier?: ReflectionRevision;
  canClear: boolean;
  onDelete: (action: Action) => void;
}) {
  const [comparing, setComparing] = useState(false);
  const [action, setAction] = useState<Action | null>(null);
  const dialog = useRef<HTMLDialogElement>(null);
  useEffect(() => { if (action) dialog.current?.showModal(); }, [action]);
  const evidence = version.evidence.filter((entry) => entry.window_id === scope.window_id);
  const hasView = version.nodes.length > 0 || Boolean(version.starting_point);
  return (
    <>
      {hasView ? <Understanding version={version} /> : (
        <p className="page__hint">{version.reason === 'clear' ? '这个会话里的看法已清空。' : '暂无可读的看法。'}</p>
      )}
      {earlier && (earlier.nodes.length > 0 || earlier.starting_point) && (
        <div className="reflection-compare">
          <button type="button" className="btn btn--ghost" aria-expanded={comparing}
            onClick={() => setComparing(!comparing)}>{comparing ? '收起对照' : '对照较早版本'}</button>
          {comparing && (
            <section aria-label="较早版本">
              <time className="reflection-meta" dateTime={earlier.created_at}>
                {formatSessionTime(earlier.created_at)} · {REASONS[earlier.reason]}
              </time>
              <Understanding version={earlier} />
            </section>
          )}
        </div>
      )}
      {evidence.length > 0 ? (
        <details className="reflection-evidence">
          <summary>查看依据 · {evidence.length} 条</summary>
          {evidence.map((entry) => {
            const path = routePath({ name: scope.channel === 'web' ? 'agentChat' : 'chat', sessionId: entry.window_id });
            const href = `${path}?${new URLSearchParams({ message: entry.message_id })}`;
            return (
              <div className="reflection-source" key={entry.message_id}>
                <strong>{entry.speaker}</strong>
                {version.starting_point?.message_ids.includes(entry.message_id) &&
                  <span className="reflection-meta"> · 她对照起点时参考了这条消息</span>}
                <blockquote>{entry.text}</blockquote>
                <div className="reflection-actions">
                  <a href={href} onClick={(event) => {
                    if (event.button !== 0 || event.metaKey || event.ctrlKey || event.altKey || event.shiftKey) return;
                    event.preventDefault();
                    navigate(href);
                  }}>前往原话</a>
                  {entry.can_forget === true && (
                    <button type="button" className="btn btn--ghost"
                      onClick={() => setAction({ kind: 'forget', messageId: entry.message_id })}>遗忘这轮对话</button>
                  )}
                </div>
              </div>
            );
          })}
        </details>
      ) : hasView && <p className="page__hint">目前没有可查看的依据。</p>}
      {canClear && hasView && (
        <button type="button" className="btn btn--ghost reflection-clear"
          onClick={() => setAction({ kind: 'clear' })}>清空当前看法</button>
      )}
      {action && (
        <dialog ref={dialog} aria-labelledby="reflection-confirm-title" className="rename-dialog"
          onCancel={() => setAction(null)}>
          <h3 id="reflection-confirm-title" className="rename-dialog__title">
            {action.kind === 'forget' ? '遗忘这轮对话及其衍生记忆？' : '清空当前看法？'}
          </h3>
          <p>{scope.subject_name} · {scopeTitle(scope)}</p>
          {action.kind === 'forget' ? (
            <blockquote>{evidence.find((entry) => entry.message_id === action.messageId)?.text}</blockquote>
          ) : <p>保留聊天记录和单独填写的关系设定。</p>}
          <div className="rename-dialog__actions">
            <button type="button" className="btn" onClick={() => setAction(null)}>取消</button>
            <button type="button" className="btn btn--danger-soft" onClick={() => onDelete(action)}>
              {action.kind === 'forget' ? '确认遗忘' : '确认清空'}
            </button>
          </div>
        </dialog>
      )}
    </>
  );
}

function ScopeDetail({ scope, reload }: { scope: ReflectionScope; reload: (notice?: string) => void }) {
  const [data, setData] = useState<RelationshipReflection | null>(null);
  const [error, setError] = useState('');
  const [revision, setRevision] = useState('');
  const [saving, setSaving] = useState(false);
  const active = useRef<AbortSignal | null>(null);

  useEffect(() => {
    const controller = new AbortController();
    const { signal } = controller;
    active.current = signal;
    void api.reflection(scope.scope_id, signal).then((detail) => {
      if (signal.aborted) return;
      if (detail.scope_id !== scope.scope_id) throw new Error('scope mismatch');
      setData(detail);
    }).catch((cause) => { if (!signal.aborted) setError(problem(cause)); });
    return () => controller.abort();
  }, [scope.scope_id]);

  async function remove(action: Action, version: ReflectionRevision) {
    const signal = active.current;
    if (saving || !signal || signal.aborted) return;
    setSaving(true);
    try {
      const result = action.kind === 'clear'
        ? await api.clearReflection(scope.scope_id, version.revision)
        : await api.forgetReflectionSource(scope.scope_id, action.messageId, version.revision);
      if (signal.aborted) return;
      if (!result.ok) throw new Error('unconfirmed');
      reload(action.kind === 'clear' ? '已清空所选会话的看法。' : '已遗忘这轮对话及其衍生记忆。');
    } catch (cause) {
      if (!signal.aborted) setError(problem(cause));
    }
  }

  if (error) return <ReadError message={error} onRetry={() => reload()} />;
  if (!data || saving) return <p role="status">{saving ? '正在处理…' : '正在读取看法…'}</p>;
  const current = data.current;
  const index = revision ? data.history.findIndex((item) => item.revision === revision) : -1;
  const version = revision ? data.history[index] : current;
  return (
    <>
      <div className="reflection-versions">
        <strong>{revision ? '历史看法' : '当前看法'}</strong>
        {data.history.length ? (
          <select className="input" aria-label="切换修订版本" value={revision}
            onChange={(event) => setRevision(event.target.value)}>
            <option value="">当前{current ? ` · ${formatSessionTime(current.created_at)} · ${REASONS[current.reason]}` : ''}</option>
            {data.history.map((item) => (
              <option key={item.revision} value={item.revision}>
                {formatSessionTime(item.created_at)} · {REASONS[item.reason]}
              </option>
            ))}
          </select>
        ) : current && <time dateTime={current.created_at}>{formatSessionTime(current.created_at)} · {REASONS[current.reason]}</time>}
      </div>
      {version ? (
        <RevisionContent key={version.revision} scope={scope} version={version} earlier={data.history[index + 1]}
          canClear={!revision && data.can_clear === true} onDelete={(action) => void remove(action, version)} />
      ) : <p className="page__hint">这个会话目前没有可读的看法。</p>}
    </>
  );
}

export function RelationshipViews({ focus = null }: {
  focus?: { kind: 'group' | 'person'; id: string } | null;
}) {
  const [attempt, setAttempt] = useState(0);
  const [scopes, setScopes] = useState<ReflectionScope[] | null>(null);
  const [error, setError] = useState('');
  const [notice, setNotice] = useState('');
  const [query, setQuery] = useState('');
  const [selected, setSelected] = useState('');
  const [linkedGroup, setLinkedGroup] = useState(() => new URLSearchParams(window.location.search).get('group'));
  useEffect(() => {
    const controller = new AbortController();
    const { signal } = controller;
    void api.reflectionScopes(signal).then((response) => {
      if (signal.aborted) return;
      setScopes(response.scopes);
      if (focus && !attempt) {
        const match = response.scopes.find(s => s.kind === focus.kind &&
          (s.kind === 'group' ? s.window_id : s.subject_id) === focus.id);
        setSelected(match?.scope_id ?? 'unavailable');
      }
    }).catch((cause) => { if (!signal.aborted) setError(problem(cause)); });
    return () => controller.abort();
  }, [attempt, focus]);

  function reload(message = '') {
    setScopes(null);
    setError('');
    setNotice(message);
    setAttempt((value) => value + 1);
  }

  if (error) return <ReadError message={error} onRetry={() => reload()} />;
  if (!scopes) return <p role="status">正在读取可查看的对象…</p>;
  const term = query.trim().toLowerCase();
  const groups = collectScopes(scopes.filter((item) =>
    (!linkedGroup || (item.kind === 'group' && item.window_id === linkedGroup)) &&
    [item.subject_name, scopeTitle(item)].join(' ').toLowerCase().includes(term)));
  // 已选窗口消失时不代选另一个人，尤其是刚清空看法之后。
  const windows = selected ? groups.find((group) => group.some((item) => item.scope_id === selected)) : groups[0];
  const scope = windows?.find((item) => item.scope_id === selected) ?? windows?.[0];
  const select = (id: string) => { setSelected(id); setNotice(''); };
  return (
    <>
      {notice && <p className="banner banner--ok" role="status">{notice}</p>}
      <div className="id-layout reflection-layout">
        <aside className="id-roster" aria-label="看法对象">
          {linkedGroup && <button type="button" className="ghost-button"
            onClick={() => setLinkedGroup(null)}>查看全部对象</button>}
          <input type="search" className="input input--small" placeholder="搜索人物、群或会话"
            aria-label="搜索人物、群或会话" value={query} onChange={(event) => { setQuery(event.target.value); select(''); }} />
          {groups.length === 0 ? <p className="page__hint">{term ? '没有匹配的对象。' : linkedGroup ? '本群暂无可查看的看法。' : '暂无可查看的对象。'}</p> : (
            <div className="identity-list id-roster__list reflection-people">
              {groups.map((group) => {
                const first = group[0]!;
                const chosen = windows === group;
                return (
                  <div key={first.scope_id} className={`id-person-row${chosen ? ' id-person-row--selected' : ''}`}>
                    <button type="button" className="id-person-row__trigger" aria-pressed={chosen}
                      onClick={() => select(first.scope_id)}>
                      <span className="id-person-row__body">
                        <span className="id-person-row__name">{first.subject_name}</span>
                        <span className="reflection-meta">
                          {first.kind === 'group' ? '群聊' : '个人'} · {scopeTitle(first)}
                          {group.length > 1 && ` 等 ${group.length} 个会话`}
                        </span>
                      </span>
                    </button>
                  </div>
                );
              })}
            </div>
          )}
          <button type="button" className="btn btn--ghost" onClick={() => { setSelected(scope?.scope_id ?? ''); reload(); }}><RefreshIcon /> 刷新</button>
        </aside>
        {scope && windows ? (
          <article className="id-dossier">
            <header className="id-dossier__head">
              <h2 className="id-dossier__name">{scope.subject_name}</h2>
              {windows.length > 1 ? (
                <select className="input" aria-label="选择来源会话" value={scope.scope_id}
                  onChange={(event) => select(event.target.value)}>
                  {windows.map((item) => <option key={item.scope_id} value={item.scope_id}>{scopeTitle(item)}</option>)}
                </select>
              ) : <span className="reflection-meta">{scopeTitle(scope)}</span>}
            </header>
            <div className="id-dossier__body reflection-body">
              <ScopeDetail key={scope.scope_id} scope={scope}
                reload={(message) => { setSelected(scope.scope_id); reload(message); }} />
            </div>
          </article>
        ) : groups.length > 0 && (
          <p className="page__hint">{selected === 'unavailable' ? '当前对象暂无可查看的内容。' : '请选择要查看的人物或群聊。'}</p>
        )}
      </div>
    </>
  );
}
