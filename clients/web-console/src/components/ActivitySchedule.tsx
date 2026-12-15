import { useState } from 'react';
import { api } from '../api';
import { explainError } from '../errors';
import { formatSessionTime } from '../format';
import type { ActivityNotice, ActivityRecord, PublicActivityReceipt } from '../types';

function progress(receipt: PublicActivityReceipt, compact = false) {
  const r = receipt.reading;
  if (receipt.status !== 'succeeded') {
    return r?.reason ?? ({empty: '没有结果', timeout: '超时', blocked: '已受限'}[receipt.status] || '未成功');
  }
  if (!r) return `返回 ${receipt.count ?? 0} 条摘要`;
  if (r.note && r.kind === 'text' && r.start != null && r.end != null && r.end > r.start) {
    return `已读正文第 ${r.start + 1}–${r.end} 字${r.truncated ? '（正文有截断）' : ''}`;
  }
  if (r.note && r.kind === 'frames' && r.seen_ms?.length) {
    if (compact) return `已理解 ${r.seen_ms.length} 帧画面`;
    return `理解了 ${r.seen_ms.map(ms => ms / 1000).join('、')} 秒的采样帧，未连续播放`;
  }
  return '无有效理解回执';
}

function PublicReading({ receipts }: { receipts?: PublicActivityReceipt[] }) {
  const latest = receipts?.at(-1);
  if (!receipts || !latest) return null;
  return <details className="life-reading">
    <summary>浏览记录 · {progress(latest, true)}</summary>
    {receipts.map(receipt => {
      const reading = receipt.reading;
      return <div key={receipt.receipt_ref}>
        <strong>{{ browser: '网页', brave: 'Brave', bilibili: 'B 站' }[receipt.source]} · {progress(receipt)}</strong>
        {reading && <span className="life-list__note">{reading.url || reading.hit}</span>}
        {reading?.quote && <q>{reading.quote}</q>}
        {reading?.note && <span>理解笔记 · {reading.note}</span>}
      </div>;
    })}
  </details>;
}

/** Owner-only inline actions on an existing record; editing a notice never edits the work. */
export function ActivitySchedule({ item, refresh }: { item: ActivityRecord; refresh: () => Promise<void> }) {
  const [open, setOpen] = useState(false);
  const [notices, setNotices] = useState<ActivityNotice[]>([]);
  const [date, setDate] = useState('');
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState('');
  const active = ['proposed', 'running', 'paused'].includes(item.state);
  const reload = async () => setNotices((await api.activityNotices(item.activity_id)).notices);
  const toggle = async () => {
    setOpen(!open); setError('');
    if (!open) try { await reload(); } catch (e) { setError(explainError(e).reason); }
  };
  const amend = async (notice: string | null, action: 'move' | 'cancel' | 'reassess') => {
    setBusy(true); setError('');
    try {
      const change = action === 'move' ? {not_before: new Date(date).toISOString()} :
        action === 'reassess' ? {reassess: true as const} : {cancel: true as const};
      await api.amendActivity(item.activity_id, notice, change);
      await Promise.all([reload(), refresh()]);
    } catch (e) { setError(explainError(e).reason); } finally { setBusy(false); }
  };
  const buttons = (id: string | null, label: string) => <>
    <button type="button" className="button button--small" disabled={busy || !date} onClick={() => void amend(id, 'move')}>改期{label}</button>
    <button type="button" className="button button--small" disabled={busy} onClick={() => void amend(id, 'cancel')}>取消{label}</button>
  </>;
  return <>
    <span className={open ? 'life-work life-work--open' : 'life-work'}>
      <button type="button" className="button button--small" aria-expanded={open} onClick={() => void toggle()}>工作与通知</button>
      {open && <span className="life-work__schedule">
        <span>{item.checkpoint?.goal} {item.checkpoint?.not_before && `工作时间：${formatSessionTime(item.checkpoint.not_before)}`}</span>
        <label className="field">新时间（本机时区）<input className="field__input" type="datetime-local" value={date} onChange={e => setDate(e.target.value)} /></label>
        {active && <span className="panel__actions">{buttons(null, '工作')}</span>}
        {item.state === 'paused' && item.checkpoint?.outcome === 'source_changed' &&
          <button type="button" className="button button--small" disabled={busy} onClick={() => void amend(null, 'reassess')}>按当前资料重新看</button>}
        {notices.map(n => <span key={n.notice_id} className="panel__actions">
          通知 · {n.window_id} · {n.cancelled_at ? '已取消' : n.not_before ? formatSessionTime(n.not_before) : '完成后'}
          {!n.cancelled_at && buttons(n.notice_id, '通知')}
        </span>)}
        {error && <span role="alert">{error}</span>}
      </span>}
    </span>
    <PublicReading receipts={item.checkpoint?.public_searches} />
  </>;
}
