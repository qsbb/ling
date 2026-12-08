import { useState } from 'react';
import { api } from '../api';
import { explainError } from '../errors';
import { formatSessionTime } from '../format';
import type { ActivityNotice, ActivityRecord } from '../types';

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
    <button type="button" disabled={busy || !date} onClick={() => void amend(id, 'move')}>改期{label}</button>
    <button type="button" disabled={busy} onClick={() => void amend(id, 'cancel')}>取消{label}</button>
  </>;
  return <span>
    <button type="button" className="button button--small" aria-expanded={open} onClick={() => void toggle()}>工作与通知</button>
    {open && <span>
      <span>{item.checkpoint?.goal} {item.checkpoint?.not_before && `工作时间：${formatSessionTime(item.checkpoint.not_before)}`}</span>
      <label>新时间（本机时区）<input type="datetime-local" value={date} onChange={e => setDate(e.target.value)} /></label>
      {active && buttons(null, '工作')}
      {item.state === 'paused' && item.checkpoint?.outcome === 'source_changed' &&
        <button type="button" disabled={busy} onClick={() => void amend(null, 'reassess')}>按当前资料重新看</button>}
      {notices.map(n => <span key={n.notice_id}>
        通知 · {n.window_id} · {n.cancelled_at ? '已取消' : n.not_before ? formatSessionTime(n.not_before) : '完成后'}
        {!n.cancelled_at && buttons(n.notice_id, '通知')}
      </span>)}
      {error && <span role="alert">{error}</span>}
    </span>}
  </span>;
}
