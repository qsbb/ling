import { useEffect, useRef, useState } from 'react';
import { jsonInit, request } from '../../api';
import { formatAsOf } from '../../connectors/model';
import { explainError } from '../../errors';
import { handover, historyCoverage, type Gap } from '../../onebotHandover';
import './qq-history.css';

type Preview = Pick<Gap, 'period' | 'receiver' | 'coverage' | 'eligible'> & {
  messages: { at: string; sender: string; text: string; archivable: boolean }[];
} & (Gap | { group?: never; instance?: never; token?: never });

export function QQHistory({ id, onRefresh }: { id: string; onRefresh: () => void }) {
  const [start, setStart] = useState('');
  const [end, setEnd] = useState('');
  const [busy, setBusy] = useState(false);
  const [preview, setPreview] = useState<Preview | null>(null);
  const [error, setError] = useState('');
  const [notice, setNotice] = useState('');
  const active = useRef<AbortController | null>(null);
  const valid = Date.parse(start) < Date.parse(end) && Date.parse(end) <= Date.now();
  const reset = () => { setPreview(null); setError(''); setNotice(''); };
  useEffect(() => () => active.current?.abort(), []);

  async function lookup(manual: boolean) {
    if (busy || (manual && !valid)) return;
    const controller = new AbortController();
    active.current = controller;
    const { signal } = controller;
    setBusy(true);
    reset();
    try {
      const period = manual ? { start: new Date(start).toISOString(), end: new Date(end).toISOString() } : {};
      const data = await request<Preview>('/v1/sessions/' + encodeURIComponent(id) + '/qq-history',
        { ...jsonInit('POST', period), signal, cache: 'no-store' });
      if (!signal.aborted) setPreview(data);
    } catch (e) { if (!signal.aborted) setError(explainError(e).reason); }
    finally { if (!signal.aborted) setBusy(false); }
  }

  async function archive() {
    if (busy || !preview?.group || !preview.token || !preview.eligible) return;
    setBusy(true);
    try {
      const data = await handover.history(preview, {
        start: preview.period[0], end: preview.period[1], candidates: null,
      }, 'archive', preview.token);
      setNotice('已补入 ' + data.added + ' 条，跳过 ' + (data.skipped ?? 0) + ' 条');
      onRefresh();
    } catch (e) { setError(explainError(e).reason); }
    finally { setPreview(null); setBusy(false); }
  }

  return <details className="qq-history" onToggle={event => {
    if (event.currentTarget.open) return;
    active.current?.abort();
    setBusy(false);
    reset();
  }}>
    <summary>补查离线消息</summary>
    <div className="qq-history__panel">
      <p>从原接收号查询 QQ 仍保留的来信。只显示本地缺少的记录，查询不会触发回复。</p>
      <button type="button" className="ghost-button" disabled={busy} onClick={() => void lookup(false)}>
        查最近一次断线
      </button>
      <label className="field"><span className="field__label">开始时间</span>
        <input className="input" type="datetime-local" step={1} value={start} disabled={busy}
          onChange={e => { reset(); setStart(e.target.value); }} /></label>
      <label className="field"><span className="field__label">结束时间（不含）</span>
        <input className="input" type="datetime-local" step={1} value={end} disabled={busy}
          onChange={e => { reset(); setEnd(e.target.value); }} /></label>
      {start && end && !valid && <p role="alert">请按本地时间填写已经结束的时段。</p>}
      <button type="button" className="ghost-button" disabled={busy || !valid}
        onClick={() => void lookup(true)}>按时段查询</button>
      {error && <p role="alert">{error}</p>}
      {busy && <p role="status">正在核实原件…</p>}
      {notice && <p role="status">{notice}</p>}
      {preview && <>
        <p role="status">接收号 {preview.receiver} · {preview.messages.length} 条本地未收录<br />
          {formatAsOf(preview.period[0])} 至 {formatAsOf(preview.period[1])}<br />
          {historyCoverage[preview.coverage] ?? '历史覆盖范围不明'}</p>
        <p>{preview.group ? '仅可补入已核实的断线时段或收件边界前的群消息。补档只保存记录，不触发回复或学习。'
          : '私聊仅在此预览，收起后清除。'}</p>
        {preview.messages.length > 0 && <ol className="qq-history__messages" aria-label="平台历史预览">
          {preview.messages.map((entry, i) => <li key={i}>
            <small>{formatAsOf(entry.at)} · {entry.sender} · {entry.archivable ? '可补档' : '仅预览'}</small>
            <div>{entry.text}</div>
          </li>)}
        </ol>}
        {preview.token && preview.eligible > 0 && <button type="button" className="button" disabled={busy}
          onClick={() => void archive()}>确认补档 {preview.eligible} 条</button>}
      </>}
    </div>
  </details>;
}
