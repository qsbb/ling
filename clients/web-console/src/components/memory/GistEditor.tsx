import { useEffect, useRef, useState } from 'react';
import { api } from '../../api';
import { explainError } from '../../errors';
import type { GistDetail, GistHistory, GistSource, HistorySelection } from '../../types';
import { ArchiveReview, ArchiveText } from './ArchiveReview';
import { ArchiveWindowSelect } from './ArchiveWindowSelect';

const excludedLabels = {
  indirect: '间接转述', forward: '合并转发', length: '长度超限或空白', no_index: '缺少原件索引',
} as const;

function pendingAge(seconds?: number | null): string {
  if (!seconds || !Number.isFinite(seconds) || seconds < 60) return '';
  const [unit, label] = seconds >= 86400 ? [86400, '天'] : seconds >= 3600 ? [3600, '小时'] : [60, '分钟'];
  return ` · 最久 ${Math.floor(seconds / unit)} ${label}`;
}

export function GistControls({ pending, retryable, oldestSeconds, onReload }: {
  pending: number; retryable?: number; oldestSeconds?: number | null; onReload: () => void;
}) {
  const [busy, setBusy] = useState(false);
  const [notice, setNotice] = useState('');
  const [history, setHistory] = useState<GistHistory | null>(null);
  const [scope, setScope] = useState<NonNullable<HistorySelection['scope']>>('all');
  const [allowModel, setAllowModel] = useState(false);
  const imports = history?.imports;
  const hasImports = imports && (imports.eligible + imports.needs_window + imports.needs_model + imports.covered > 0
    || (!!imports.window_id && imports.windows.length > 1));
  const showModel = scope !== 'messages' && imports && imports.needs_model > 0;
  const eligible = (scope === 'imports' ? 0 : history?.messages ?? history?.eligible ?? 0)
    + (scope !== 'messages' ? imports?.eligible ?? 0 : 0);
  const reading = useRef<AbortController | null>(null);
  const active = history?.state === 'running' || history?.state === 'paused';
  useEffect(() => () => reading.current?.abort(), []);

  async function scan(action?: Parameters<typeof api.controlHistory>[0], windowId?: string) {
    reading.current?.abort();
    const controller = new AbortController();
    reading.current = controller;
    setNotice('');
    setBusy(true);
    try {
      const selection: HistorySelection = {};
      if (action === 'start' && hasImports) {
        selection.scope = scope;
        if (scope !== 'messages' && imports?.window_id) {
          selection.window_id = imports.window_id;
          if (allowModel && showModel && imports.scope_ref && imports.model) {
            selection.model_ref = imports.model.model_ref;
            selection.scope_ref = imports.scope_ref;
            selection.allow_model_transfer = true;
          }
        }
      }
      const state = action ? await api.controlHistory(action, history?.run, selection)
        : await api.gistHistory(controller.signal, windowId);
      if (!controller.signal.aborted) {
        setHistory(state);
        setAllowModel(false);
        if (state.state === 'complete' && active) onReload();
        if (!state.imports || (!state.imports.window_id && !state.imports.eligible
          && !state.imports.needs_model && !state.imports.needs_window)) {
          setScope('all');
        }
      }
    } catch (error) {
      if (!controller.signal.aborted) {
        setAllowModel(false);
        if (!action) setHistory(null);
        setNotice(explainError(error).reason);
      }
    } finally {
      if (!controller.signal.aborted) setBusy(false);
    }
  }
  async function queue(action: 'history' | 'retry') {
    setBusy(true);
    try {
      const { queued } = await api.refreshGists(action);
      setHistory(null);
      setNotice(queued ? '已交给后台整理，稍后刷新查看。' :
        action === 'history' ? '没有可补充的记录。' : '现有任务仍在排队或处理中。');
      if (queued) onReload();
    } catch (error) {
      setNotice(explainError(error).reason);
    } finally {
      setBusy(false);
    }
  }
  return (
    <div className="mg-gist-controls">
      {pending > 0 && <span role="status">{pending} 段待整理{pendingAge(oldestSeconds)}</span>}
      {(retryable ?? pending) > 0 && <button className="ghost-button" disabled={busy} onClick={() => void queue('retry')}>
        {retryable === undefined ? '重试未完成的整理' : `重试 ${retryable} 项中断的整理`}
      </button>}
      {!history && <button type="button" className="ghost-button" disabled={busy}
        onClick={() => void scan()}>整理旧记录</button>}
      {history && <>
        {active ? <>
          <span role="status">{history.state === 'paused' ? '已暂停' : '分批整理中'} · 已排队 {history.queued} 条，
            已直接整理 {history.projected ?? 0} 条，跳过 {history.skipped} 条</span>
          <button type="button" className="ghost-button" disabled={busy} onClick={() => void scan()}>更新进度</button>
          <button type="button" className="ghost-button" disabled={busy}
            onClick={() => void scan(history.state === 'paused' ? 'resume' : 'pause')}>
            {history.state === 'paused' ? '继续整理' : '暂停'}
          </button>
          <button type="button" className="ghost-button" disabled={busy} onClick={() => void scan('cancel')}>停止后续批次</button>
        </> : <>
          <span role="status">
            {history.state === 'complete' && `已扫描完，已排队 ${history.queued} 条，已直接整理 ${history.projected ?? 0} 条，跳过 ${history.skipped} 条。`}
            {history.state === 'cancelled' && '已停止后续批次。'}
            {!hasImports && history.eligible !== undefined && `还有 ${history.eligible} 条私聊记录可检查。整理时会把获准的发言交给记忆模型。`}
          </span>
          {hasImports && imports && (
            <div className="mg-history-options">
              <label className="mem-field">
                <span>整理范围</span>
                <select aria-label="整理范围" className="field__input" value={scope} disabled={busy}
                  onChange={e => { setScope(e.target.value as typeof scope); setAllowModel(false); }}>
                  <option value="all">私聊发言和导入记录</option>
                  <option value="imports">仅导入记录</option>
                  <option value="messages">仅私聊发言</option>
                </select>
              </label>
              {scope !== 'messages' && <>
                {imports.windows.length > 1 &&
                  <ArchiveWindowSelect windows={imports.windows} value={imports.window_id} disabled={busy}
                    empty="选择私聊后再整理导入记录" onChange={id => void scan(undefined, id)} />}
                {imports.windows.length === 1 && <span>接续到私聊 {imports.windows[0]!.title || '未命名私聊'} · {imports.windows[0]!.channel}</span>}
                <span>{imports.covered} 条已有整理或处理记录，{imports.eligible} 条短摘要可直接整理。</span>
                {!imports.window_id && (imports.needs_window > 0 || showModel) && <span>
                  {imports.windows.length ? '请选择接续私聊。' : '暂无可接续的本人私聊。'}
                  {imports.needs_window} 条短摘要、{imports.needs_model} 条长摘要等待接续。
                </span>}
                {showModel && imports.window_id && (
                  imports.model && imports.scope_ref
                    ? <label className="mg-history-consent">
                        <input type="checkbox" checked={allowModel} disabled={busy} onChange={e => setAllowModel(e.target.checked)} />
                        <span>同意把 {imports.needs_model} 条长摘要（约 {imports.model_characters.toLocaleString()} 字）和角色信息
                          分段发送给 {imports.model.model_id}（{imports.model.destination}）。
                          每段最多 {imports.section_length} 字，失败可重试。</span>
                      </label>
                    : <span>记忆整理模型未就绪，{imports.needs_model} 条长摘要可以稍后再整理。</span>
                )}
              </>}
              {scope !== 'imports' && !!history.messages && <span>{history.messages} 条私聊发言将交给记忆模型整理。</span>}
            </div>
          )}
          {history.excluded && Object.values(history.excluded).some(Boolean) && (
            <details className="mg-muted">
              <summary>未纳入的记录</summary>
              {Object.entries(excludedLabels).map(([id, label]) => {
                const count = history.excluded?.[id as keyof typeof excludedLabels];
                return count ? <div key={id}>{label} {count} 条</div> : null;
              })}
            </details>
          )}
          {(eligible > 0 || (allowModel && showModel)) && <>
            {!hasImports && <button type="button" className="ghost-button" disabled={busy} onClick={() => void queue('history')}>只整理最近一批</button>}
            <button type="button" className="button button--small" disabled={busy} onClick={() => void scan('start')}>
              {hasImports ? `开始整理 ${eligible + (allowModel && showModel ? imports?.needs_model ?? 0 : 0)} 条` : '分批整理全部'}
            </button>
          </>}
        </>}
        <button className="ghost-button" disabled={busy} onClick={() => setHistory(null)}>收起</button>
      </>}
      {notice && <span role="status">{notice}</span>}
    </div>
  );
}

type Change = Parameters<typeof api.changeGist>[1];
type Mode = 'read' | 'correct' | 'split' | 'unmerge' | 'remove' | 'forget' | 'retain';

export function GistEditor({ item, onChanged, trail = [], sameAsSource = false }: {
  item: GistDetail; onChanged: () => void; trail?: string[]; sameAsSource?: boolean;
}) {
  const [mode, setMode] = useState<Mode>('read');
  const [review, setReview] = useState<{ ticket: string; turns: number; events?: number; shares?: number } | null>(null);
  const [selected, setSelected] = useState<number | null>(null);
  const [related, setRelated] = useState<GistDetail | null>(null);
  const [original, setOriginal] = useState<GistSource | null>(null);
  const [busy, setBusy] = useState(false);
  const [notice, setNotice] = useState('');
  const [pieces, setPieces] = useState([{ title: item.title, gist: item.gist, sources: [] as number[] }]);
  const controller = useRef<AbortController | null>(null);
  const indexes = Array.from({ length: item.source_count }, (_, i) => i);
  const links = item.related?.filter(link => !trail.includes(link.id));
  const isArchive = (i: number) => item.kind === 'archive' || item.archive_positions?.includes(i);
  useEffect(() => () => controller.current?.abort(), []);

  async function open(position: number | null) {
    controller.current?.abort();
    setOriginal(null);
    setSelected(position);
    setNotice('');
    if (position === null) return;
    const request = new AbortController();
    controller.current = request;
    try {
      const data = await api.gistSource(item, position, request.signal);
      if (!request.signal.aborted) setOriginal(data);
    } catch (error) {
      if (!request.signal.aborted) setNotice(explainError(error).reason);
    }
  }

  async function showRelated(link: NonNullable<GistDetail['related']>[number]) {
    controller.current?.abort();
    setOriginal(null);
    setSelected(null);
    setNotice('');
    setBusy(true);
    const request = new AbortController();
    controller.current = request;
    try {
      const data = await api.memoryGraphEvent(`${link.id}-r${link.revision}`, request.signal);
      if (request.signal.aborted) return;
      const other = data.experience;
      if (!other || other.id !== link.id || other.revision !== link.revision || other.kind === 'period') {
        setNotice('这段经历已变化，请刷新星图。');
        return;
      }
      setRelated(other);
    } catch (error) {
      if (!request.signal.aborted) setNotice(explainError(error).reason);
    } finally {
      if (!request.signal.aborted) setBusy(false);
    }
  }

  async function change(update: Change) {
    controller.current?.abort();
    setBusy(true);
    setNotice('');
    try {
      await api.changeGist(item, update);
      onChanged();
    } catch (error) {
      setNotice(explainError(error).reason);
      setOriginal(null);
      setSelected(null);
      setMode('read');
      setBusy(false);
    }
  }

  async function preview(action: 'forget' | 'remove') {
    const position = action === 'forget' ? selected : null;
    if (action === 'forget' && position === null) return;
    setNotice('');
    setBusy(true);
    setReview(null);
    try {
      const result = await api.gistImpact(item, action, position ?? undefined);
      setReview(result);
      setMode(action);
    } catch (error) {
      setNotice(explainError(error).reason);
      setOriginal(null);
      setSelected(null);
    } finally {
      setBusy(false);
    }
  }

  async function retain() {
    const { title, gist } = pieces[0]!;
    setBusy(true);
    setNotice('');
    try {
      const result = await api.retainGist(item, title, gist, review?.ticket);
      if (result.ticket && result.turns) setReview({ ticket: result.ticket, turns: result.turns, events: result.events, shares: result.shares });
      else if (result.id) onChanged();
      else setNotice('请重新核对大意和来源。');
    } catch (error) {
      setReview(null);
      setNotice(explainError(error).reason);
    } finally {
      setBusy(false);
    }
  }

  function edit(split: boolean) {
    setPieces(split
      ? [0, 1].map(() => ({ title: '', gist: '', sources: indexes.length === 1 ? [0] : [] }))
      : [{ title: item.title, gist: item.gist, sources: indexes }]);
    setMode(split ? 'split' : 'correct');
  }
  if (related) return (
    <section>
      <button className="ghost-button" type="button" onClick={() => setRelated(null)}>
        {item.kind === 'period' ? '返回整理后的经历' : '返回上一段经历'}</button>
      <h4>{related.title}</h4>
      <GistEditor key={related.id} item={related} onChanged={onChanged} trail={[...trail, item.id]} />
    </section>
  );
  return (
    <div className="mg-gist">
      {item.kind === 'period' && <small>
        {item.relation === 'impression' ? '这段印象可能已有变化' : item.relation === 'followup' ? '同一件事的后续'
          : item.relation === 'merge' ? '合并的经历' : '后来的更正'}
        {item.relation !== 'impression' && item.since && ` · 从 ${item.since.slice(0, 10)} 起`}
      </small>}
      {item.kind === 'confirmed' && <small>本人确认的大意，原话不再用于记忆</small>}
      {item.kind === 'archive' && <small>{sameAsSource ? '沿用上面的旧摘要' : '旧插件摘要'} · 仅作历史参考</small>}
      {!sameAsSource && <p>{item.gist}</p>}
      {item.detail && <details><summary>回想细节</summary><p>{item.detail}</p></details>}
      {item.relation !== 'impression' && !!links?.length && mode === 'read' && (
        <details className="mg-related-events">
          <summary>{item.kind === 'period' ? '整理前的经历' : '相关经历 · ' + links.length}</summary>
          {links.map(link => <button key={link.id} type="button" className="ghost-button"
            disabled={busy} onClick={() => void showRelated(link)}>
            {link.via && <small>{({ topic: '共同话题', object: '同一对象', followup: '前因与后续', impression: '阶段印象' })[link.via]} · {link.label}</small>}
            {link.title}
          </button>)}
        </details>
      )}
      {item.can_review && mode === 'read' && !item.muted && <ArchiveReview item={item} onReload={onChanged} />}
      {item.muted && <span className="mg-muted">已设为不主动提起</span>}
      {notice && <span role="alert">{notice}</span>}
      <div className="mg-gist-actions">
        {indexes.map(i => <button key={i} type="button" disabled={busy || mode === 'forget'}
          className="button button--small" aria-pressed={selected === i}
          onClick={() => void open(selected === i ? null : i)}>
          {isArchive(i) ? selected === i ? '收起摘要' : '核对旧摘要'
            : selected === i ? '收起原话' : item.time_source === i ? '核对时段原话' : '核对原话'}{indexes.length > 1 ? ` ${i + 1}` : ''}
        </button>)}
      </div>
      {selected !== null && !original && !notice && <span role="status">正在核对来源…</span>}
      {original && <blockquote>
        <small>{original.role === 'archive'
          ? (original.source === 'astrbot_livingmemory' ? 'LivingMemory' : '我会牢牢记住你') + (original.corrected ? ' · 已纠正摘要' : ' · 导入摘要')
          : original.role === 'user' ? '我' : '角色'} · {new Date(original.at).toLocaleString('zh-CN', { hour12: false })}</small>
        <ArchiveText source={original} />
        {mode === 'read' && original.role !== 'actor' && <button type="button" className="ghost-button"
          disabled={busy} onClick={() => void preview('forget')}>忘掉这条来源</button>}
      </blockquote>}
      {mode === 'read' ? (
        <div className="mg-gist-actions">
          <button className="ghost-button" disabled={busy} onClick={() => edit(false)}>纠正理解</button>
          {item.can_unmerge && <button className="ghost-button" disabled={busy}
            onClick={() => setMode('unmerge')}>分开保留</button>}
          {item.kind !== 'period' && indexes.length > 0 && <>
            <button className="ghost-button" disabled={busy} onClick={() => edit(true)}>拆分经历</button>
            {item.kind !== 'archive' && <button className="ghost-button" disabled={busy} onClick={() => {
              edit(false);
              setReview(null);
              setMode('retain');
            }}>只留大意</button>}
          </>}
          <button className="ghost-button" disabled={busy}
            onClick={() => void change({ action: item.muted ? 'resume' : 'mute' })}>
            {item.muted ? '允许主动提起' : '不主动提起'}
          </button>
          <button className="ghost-button" disabled={busy} onClick={() => void preview('remove')}>移除经历</button>
        </div>
      ) : (
        <form onSubmit={event => {
          event.preventDefault();
          const first = pieces[0]!;
          if (mode === 'correct') void change({ action: 'correct', title: first.title, gist: first.gist });
          if (mode === 'retain') void retain();
          if (mode === 'split') void change({ action: 'split', pieces });
          if (mode === 'unmerge') void change({ action: 'unmerge' });
          if (mode === 'remove' && review) void change({ action: 'remove', ticket: review.ticket });
          if (mode === 'forget' && selected !== null && review) {
            void change({ action: 'forget', position: selected, ticket: review.ticket });
          }
        }}>
          {review && review.events !== undefined && ['remove', 'forget', 'retain'].includes(mode) &&
            <p>将停用 {review.events} 条经历{review.shares ? `，撤销 ${review.shares} 个待发分享` : ''}。</p>}
          {mode === 'forget' && <p>{original?.role === 'archive'
            ? '将遗忘这条导入记录、已核实的同源副本和依赖它们的经历。再次导入时会跳过这些来源。'
            : '这轮聊天仍可查看，原话和依赖它的内容将不再用于记忆。'}旧备份按保留期清理。此操作无法撤销。</p>}
          {mode === 'unmerge' && <p>恢复整理前的两段经历，以后可以分别回想。合并后的大意将被移除。</p>}
          {mode === 'remove' && <p>{item.can_unmerge
            ? '合并后的大意和原来的两段经历都会停止用于回想。若要保留原来的两段，请取消并选择「分开保留」。'
            : '从星图和回想中移除这段经历。原始记录仍可查看。'}</p>}
          {mode === 'retain' && <p>{review
            ? `确认后会停用 ${review.turns} 轮原话及其派生记忆，可能影响同批其他经历。聊天记录仍可查看。下面的大意将作为你确认的内容参与回忆。此操作无法撤销。`
            : '请核对并改写要保留的内容。原聊天仍可查看，原话不再作为历史或记忆送给模型。旧备份按保留期清理，已发出的内容无法收回。'}</p>}
          {(mode === 'split' || mode === 'correct' || mode === 'retain') && pieces.map((piece, index) => {
            const update = (patch: Partial<typeof piece>) =>
              setPieces(prev => prev.map((p, i) => i === index ? { ...p, ...patch } : p));
            return <fieldset key={index} disabled={busy || (mode === 'retain' && !!review)}>
              <legend>{mode === 'split' ? `经历 ${index + 1}` : mode === 'retain' ? '只留大意' : '纠正理解'}</legend>
              <label>标题<input aria-label="标题" value={piece.title} maxLength={120} required
                onChange={e => update({ title: e.target.value })} /></label>
              <label>大意<textarea aria-label="大意" rows={3} value={piece.gist} maxLength={240} required
                onChange={e => update({ gist: e.target.value })} /></label>
              {mode === 'split' && indexes.map(i => <label key={i}>
                <input type="checkbox" checked={piece.sources.includes(i)}
                  onChange={e => update({ sources: e.target.checked
                    ? [...piece.sources, i] : piece.sources.filter(n => n !== i) })} />
                {isArchive(i) ? '旧摘要' : '原话'} {i + 1}
              </label>)}
            </fieldset>;
          })}
          <div className="mg-gist-actions">
            <button type="submit" className="button button--small"
              disabled={busy || (mode === 'split' && pieces.some(p => !p.sources.length))
                || ((mode === 'forget' || mode === 'remove') && !review)}>
              {mode === 'retain' ? (review ? '确认仅保留大意' : '预览影响')
                : mode === 'forget' ? '确认忘掉' : mode === 'remove' ? '确认移除'
                  : mode === 'unmerge' ? '确认分开' : '保存'}
            </button>
            <button type="button" className="ghost-button" disabled={busy}
              onClick={() => { setReview(null); setMode('read'); }}>取消</button>
          </div>
        </form>
      )}
    </div>
  );
}
