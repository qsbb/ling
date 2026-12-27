import { useEffect, useRef, useState } from 'react';
import { api, ApiError } from '../../api';
import { explainError } from '../../errors';
import type { GistDetail, GistSource } from '../../types';

type Options = Awaited<ReturnType<typeof api.comparableGists>>;

export function ArchiveText({ source }: { source: GistSource }) {
  const mark = useRef<HTMLElement>(null);
  useEffect(() => {
    const note = mark.current;
    const view = note?.parentElement;
    if (note && view && view.scrollHeight > view.clientHeight) {
      view.scrollTop = note.getBoundingClientRect().top - view.getBoundingClientRect().top + view.scrollTop
        - view.clientHeight / 4;
    }
  }, [source]);
  if (!source.span) return <p>{source.text}</p>;
  // Offsets in the archive are Unicode code points, including emoji.
  const chars = Array.from(source.text);
  const [start, end] = source.span;
  return <p>{chars.slice(0, start).join('')}<mark ref={mark}>{chars.slice(start, end).join('')}</mark>
    {chars.slice(end).join('')}</p>;
}

export function ArchiveReview({ item, onReload }: { item: GistDetail; onReload: () => void }) {
  const [query, setQuery] = useState('');
  const [options, setOptions] = useState<Options>();
  const [id, setId] = useState('');
  const [busy, setBusy] = useState(false);
  const [notice, setNotice] = useState('');
  const request = useRef<AbortController | null>(null);
  useEffect(() => () => request.current?.abort(), []);
  const other = options?.items.find(candidate => candidate.id === id);
  const status = other?.review_state;
  const canSend = !status || status === 'interrupted';

  async function search(refresh = false) {
    request.current?.abort();
    const controller = new AbortController();
    request.current = controller;
    setBusy(true);
    setNotice('');
    if (!refresh) {
      setId('');
      setOptions(undefined);
    }
    try {
      const page = await api.comparableGists(item, query.trim(), controller.signal);
      if (controller.signal.aborted) return;
      // A merge replaces the two selected revisions. Reopen the record
      // instead of presenting the superseded selection as still pending.
      if (refresh && !page.items.some(row => row.id === id && row.revision === other?.revision)) {
        onReload();
        return;
      }
      setOptions(page);
    } catch (err) {
      if (controller.signal.aborted) return;
      if (refresh && err instanceof ApiError && [404, 409].includes(err.status)) {
        onReload();
        return;
      }
      setNotice(explainError(err).reason);
      setOptions(undefined);
      setId('');
    } finally {
      if (!controller.signal.aborted) setBusy(false);
    }
  }

  async function send() {
    if (!other || busy || !canSend || !options?.model) return;
    setBusy(true);
    setNotice('');
    try {
      const result = await api.reviewGists(item, other, options.model.model_ref);
      setOptions({ ...options, items: options.items.map(row =>
        row.id === id ? { ...row, review_state: result.state } : row) });
    } catch (err) {
      setNotice(explainError(err).reason + ' 请重新查找后再试。');
      setOptions(undefined);
      setId('');
    } finally {
      setBusy(false);
    }
  }

  return (
    <details className="mg-archive-review" onToggle={event => {
      if (event.currentTarget.open && !options && !busy) void search();
    }}>
      <summary>和另一段经历一起整理</summary>
      <form onSubmit={e => { e.preventDefault(); void search(); }}>
        <div className="mg-archive-search">
          <input value={query} maxLength={200} aria-label="搜索同一私聊的经历" placeholder="搜索同一私聊的经历"
            onChange={e => { setQuery(e.target.value); setOptions(undefined); setId(''); setNotice(''); }}
            disabled={busy} />
          <button type="submit" className="ghost-button" disabled={busy}>查找</button>
        </div>
        {busy && <span role="status">处理中…</span>}
        {options && options.items.length === 0 && <small>没有找到其他独立的经历，可以试试别的词。</small>}
        {options && options.items.length > 0 && <>
          <select aria-label="选择另一段经历" className="field__input" value={id}
            disabled={busy} onChange={e => { setId(e.target.value); setNotice(''); }}>
            <option value="" disabled>选择另一段经历</option>
            {options.items.map(row => <option key={row.id} value={row.id}>
              {row.mentioned_at} · {row.kind === 'archive' ? '导入' : '对话'} · {row.title}
            </option>)}
          </select>
          {options.items.length === 50 && <small>仅列最近 50 条匹配项，可缩小搜索范围。</small>}
          {other && <p>{other.gist}</p>}
          {status && <span role="status">{{
            pending: '已排队。可以刷新查看进度。',
            interrupted: '上次整理未完成。原来的两段仍保留，可以重新确认后再试。',
            empty: '已核对，没有足够依据建立关联，两段经历仍分别保留。',
            reviewed: '这两段已经整理过，可以查看整理结果。',
          }[status]}</span>}
          {other && canSend && (options.model ? <>
            <small>将把这两段经历的标题、大意、日期、来源类型、是否纠正过和角色信息发给
              <strong> {options.model.model_id}（{options.model.destination}）</strong>。
              如果是同一件事的后续，会保留两段。确认重复或更正时会合并展示。</small>
            <button type="button" className="button button--small" disabled={busy}
              onClick={() => void send()}>确认发送并整理</button>
          </> : <small>记忆整理模型还未就绪，暂时无法比较。</small>)}
        </>}
        {notice && <span role="status">{notice}</span>}
        {status === 'pending' && <button type="button" className="ghost-button" disabled={busy}
          onClick={() => void search(true)}>刷新整理结果</button>}
        {status === 'reviewed' && <button type="button" className="ghost-button" disabled={busy}
          onClick={onReload}>查看整理结果</button>}
      </form>
    </details>
  );
}
