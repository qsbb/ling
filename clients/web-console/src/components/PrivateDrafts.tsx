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
  const [revision, setRevision] = useState(0);
  const [items, setItems] = useState<PrivateDraft[]>([]);
  const [message, setMessage] = useState('');
  const [selected, setSelected] = useState<{id: string; text?: string; error?: string}>();
  const readingRequest = useRef<AbortController | null>(null);
  const refresh = useCallback(() => {
    readingRequest.current?.abort();
    setSelected(undefined);
    setItems([]);
    setRevision(n => n + 1);
  }, []);
  useEffect(() => {
    if (!open) return;
    const controller = new AbortController();
    const { signal } = controller;
    const unsubscribe = watchPrivateSources(change => {
      if (change === 'source') refresh();
    });
    setMessage('正在核对私稿…');
    void request<PrivateDraft[]>(privateDrafts, { signal, cache: 'no-store' }).then(rows => {
      if (signal.aborted) return;
      setItems(rows);
      setMessage(rows.length ? '' : '暂时没有可查看的私稿。');
    }).catch(() => {
      if (!signal.aborted) setMessage('私稿列表暂时无法读取，请稍后刷新。');
    });
    return () => {
      controller.abort();
      readingRequest.current?.abort();
      unsubscribe();
    };
  }, [open, revision, refresh]);

  async function read(item: PrivateDraft) {
    readingRequest.current?.abort();
    const id = item.activity_id;
    if (selected?.id === id) {
      setSelected(undefined);
      return;
    }
    setSelected({id});
    const controller = new AbortController();
    readingRequest.current = controller;
    const { signal } = controller;
    const path = privateDrafts + '/' + encodeURIComponent(id) + '?version=' + item.version;
    try {
      const body = await request<{text: string}>(path, { signal, cache: 'no-store' });
      if (!signal.aborted) setSelected({id, text: body.text});
    } catch (cause) {
      if (signal.aborted) return;
      if (cause instanceof ApiError && [401, 403, 404].includes(cause.status)) refresh();
      else setSelected({id, error: '私稿暂时无法打开，请稍后重试。'});
    }
  }

  return <details className="panel mem-section private-practice" onToggle={event => {
    setOpen(event.currentTarget.open);
    if (!event.currentTarget.open) refresh();
  }}>
    <summary><h2>试写的私稿</h2></summary>
    {open && <>
      <p className="panel__note">每次试写只展示最近保存的一稿，仅你可见。分几次完成的作品可在「此刻与日程」的「持续事项」里查看。</p>
      <div className="private-practice__actions">
        <button type="button" className="btn mem-action" onClick={refresh}>刷新私稿</button>
        {message && <span role="status" className="panel__note">{message}</span>}
      </div>
      {items.map(item => {
        const reading = selected?.id === item.activity_id;
        return <article key={item.activity_id} className="private-practice__record">
          <strong>{item.title}</strong>
          <div className="private-practice__actions">
            <span className="panel__note">{item.started_at && formatSessionTime(item.started_at) + ' · '}{states[item.state] || '已保存'}</span>
            <button type="button" className="btn mem-action" aria-expanded={reading}
              onClick={() => void read(item)}>{reading ? '收起私稿' : '阅读私稿'}</button>
          </div>
          {reading && (selected.text
            ? <p className="private-practice__artifact">{bodyBelowTitle(selected.text, item.title)}</p>
            : <p role="status" className="panel__note">{selected.error || '正在核对稿件…'}</p>)}
        </article>;
      })}
    </>}
  </details>;
}
