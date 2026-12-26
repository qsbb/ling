import { useCallback, useEffect, useRef, useState } from 'react';
import { ApiError, request } from '../api';
import { formatSessionTime } from '../format';
import { watchPrivateSources } from '../privateWorks';

type PrivateDraft = {
  activity_id: string;
  version: number;
  title: string;
  started_at: string | null;
  state: string;
};
const privateDrafts = '/v1/life/drafts';

const states: Record<string, string> = {
  completed: '已收尾', paused: '已暂停', cancelled: '已放下', failed: '未完成',
};

function bodyBelowTitle(text: string, title: string) {
  // Render as plain text. Never load links or images mentioned by a manuscript.
  const heading = text.trimStart().match(/^#{1,6}[ \t]+([^\r\n]+)\r?\n+/);
  if (!heading || heading[1]?.trim() !== title) return text;
  return text.trimStart().slice(heading[0].length) || text;
}

export function PrivateDrafts() {
  const [open, setOpen] = useState(false);
  return <details className="panel mem-section private-practice" onToggle={event => setOpen(event.currentTarget.open)}>
    <summary><h2>试写的私稿</h2></summary>
    {open && <DraftList />}
  </details>;
}

function edition(item: PrivateDraft) {
  return privateDrafts + '/' + encodeURIComponent(item.activity_id) + '?version=' + item.version;
}

async function load<T>(path: string, signal: AbortSignal) {
  // A synchronous unmount, including StrictMode's initial cleanup, must cancel before fetch.
  await Promise.resolve();
  signal.throwIfAborted();
  return request<T>(path, { signal, cache: 'no-store' });
}

function DraftList() {
  const [items, setItems] = useState<PrivateDraft[]>([]);
  const [message, setMessage] = useState('正在核对私稿…');
  const [selected, setSelected] = useState<string>();
  const pending = useRef<AbortController | null>(null);

  const check = useCallback(async () => {
    if (document.hidden || pending.current) return;
    const controller = new AbortController();
    pending.current = controller;
    const { signal } = controller;
    try {
      // This list rechecks the original source, the save receipt and the actual file.
      const rows = await load<PrivateDraft[]>(privateDrafts, signal);
      if (signal.aborted) return;
      if (!Array.isArray(rows) || rows.some(row => typeof row?.activity_id !== 'string' || !Number.isSafeInteger(row.version)
        || typeof row.title !== 'string')) throw new Error('私稿清单不完整');
      setItems(rows);
      setSelected(current => current && rows.some(row => edition(row) === current) ? current : undefined);
      setMessage(rows.length ? '' : '暂时没有可查看的私稿。');
    } catch (cause) {
      if (signal.aborted) return;
      setItems([]);
      setSelected(undefined);
      setMessage(cause instanceof ApiError && [401, 403].includes(cause.status)
        ? '当前账号无法查看私稿。' : '私稿列表暂时无法读取，请稍后刷新。');
    } finally {
      if (pending.current === controller) pending.current = null;
    }
  }, []);

  // Keep only the selected edition while away. Returning requires both a fresh
  // list and a fresh, version-specific read before showing any private text.
  const recheck = useCallback(() => {
    pending.current?.abort();
    pending.current = null;
    setItems([]);
    setMessage('正在核对私稿…');
    void check();
  }, [check]);
  const refresh = useCallback(() => {
    setSelected(undefined);
    recheck();
  }, [recheck]);

  useEffect(() => {
    void check();
    const stop = watchPrivateSources(change => { if (change === 'source') refresh(); });
    document.addEventListener('visibilitychange', recheck);
    window.addEventListener('focus', check);
    return () => {
      pending.current?.abort();
      pending.current = null;
      stop();
      document.removeEventListener('visibilitychange', recheck);
      window.removeEventListener('focus', check);
    };
  }, [check, recheck, refresh]);

  useEffect(() => {
    const timer = window.setInterval(check, selected ? 5_000 : 60_000);
    return () => window.clearInterval(timer);
  }, [check, selected]);

  return <>
    <p className="panel__note">每次试写只展示最近保存的一稿，仅你可见。分几次完成的作品可在「此刻与日程」的「持续事项」里查看。</p>
    <div className="private-practice__actions">
      <button type="button" className="btn mem-action" onClick={refresh}>刷新私稿</button>
      {message && <span role="status" className="panel__note">{message}</span>}
    </div>
    {items.map(item => {
      const path = edition(item);
      const reading = selected === path;
      return <article key={path} className="private-practice__record">
        <strong>{item.title}</strong>
        <div className="private-practice__actions">
          <span className="panel__note">{item.started_at && formatSessionTime(item.started_at) + ' · '}{states[item.state] || '已保存'}</span>
          <button type="button" className="btn mem-action" aria-expanded={reading}
            onClick={() => setSelected(reading ? undefined : path)}>{reading ? '收起私稿' : '阅读私稿'}</button>
        </div>
        {reading && <DraftBody path={path} title={item.title} refresh={refresh} />}
      </article>;
    })}
  </>;
}

function DraftBody({ path, title, refresh }: { path: string; title: string; refresh: () => void }) {
  const [text, setText] = useState<string>();
  const [failed, setFailed] = useState(false);
  useEffect(() => {
    const controller = new AbortController();
    const { signal } = controller;
    void load<{text: string}>(path, signal).then(body => {
      if (!body.text?.trim()) throw new Error('未能读到私稿正文');
      if (!signal.aborted) setText(body.text);
    }).catch(cause => {
      if (signal.aborted) return;
      if (cause instanceof ApiError && [401, 403, 404].includes(cause.status)) refresh();
      else setFailed(true);
    });
    return () => controller.abort();
  }, [path, refresh]);
  return text ? <p className="private-practice__artifact">{bodyBelowTitle(text, title)}</p>
    : <p role="status" className="panel__note">{failed ? '私稿暂时无法打开，请稍后重试。' : '正在核对稿件…'}</p>;
}
