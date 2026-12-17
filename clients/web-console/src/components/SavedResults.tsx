import { useEffect, useRef, useState } from 'react';
import { request } from '../api';
import './saved-results.css';

type Entry = { id: string; revision: number; ref: number; title: string; at: string };

export function SavedResults({ session }: { session: string }) {
  const ref = useRef<HTMLDialogElement>(null);
  const [open, toggle] = useState(false);
  const [items, list] = useState<Entry[]>([]);
  const [reading, show] = useState<{ item: Entry; body: string } | null>(null);
  const [confirm, ask] = useState(false);
  const [busy, pending] = useState(false);
  const [error, report] = useState(false);
  const version = useRef(0);
  const root = '/v1/sessions/' + encodeURIComponent(session) + '/saved-results';
  const load = async (entry?: Entry, revoke = false) => {
    const current = ++version.current;
    pending(true);
    ask(false);
    report(false);
    show(null);
    try {
      if (!entry) {
        const result = await request<Entry[]>(root, { cache: 'no-store' });
        if (version.current === current) list(result);
      } else {
        const path = root + '/' + encodeURIComponent(entry.id) + '/' + entry.revision + '/' + entry.ref;
        if (revoke) {
          await request(path + '/withdraw', { method: 'POST', headers: { 'Content-Type': 'application/json' }, body: '{}' });
          if (version.current === current) list(old => old.filter(i => i.id !== entry.id));
        } else {
          const result = await request<{ body: string }>(path, { cache: 'no-store' });
          if (version.current === current) show({ item: entry, body: result.body });
        }
      }
    } catch {
      if (version.current === current) {
        list([]);
        report(true);
      }
    } finally {
      if (version.current === current) pending(false);
    }
  };
  useEffect(() => {
    if (!open) return;
    ref.current?.showModal();
    return () => { ++version.current; };
  }, [open]);
  const close = () => {
    ++version.current;
    ref.current?.close();
    toggle(false);
    show(null);
    list([]);
    ask(false);
  };
  return <>
    <button type="button" className="ghost-button" onClick={() => { toggle(true); void load(); }}>取阅作品</button>
    {open && <dialog className="saved-results" ref={ref} aria-label="本会话的定稿" onCancel={close}>
      <header><h2>本会话的定稿</h2><button type="button" className="ghost-button" onClick={close}>关闭</button></header>
      {busy ? <p role="status">读取中…</p> : error ? <p role="alert">作品或权限已变化，请重新打开。</p>
        : reading ? <>
          <h3>{reading.item.title}</h3>
          <pre>{reading.body}</pre>
          <footer>
            <button className="ghost-button" onClick={() => void load()}>返回列表</button>
            {confirm ? <>
              <span>关闭后将无法再从这里取阅。</span>
              <button className="button button--small" onClick={() => void load(reading.item, true)}>确认关闭取阅</button>
              <button className="ghost-button" onClick={() => ask(false)}>取消</button>
            </> : <button className="ghost-button" onClick={() => ask(true)}>关闭本项取阅</button>}
          </footer>
        </> : !items.length ? <p>还没有约定仅保存且已核对的定稿。</p> :
          items.map(item => <button type="button" className="saved-results__item" key={item.id} onClick={() => void load(item)}>
            {item.title}<small>第 {item.revision} 版 · {new Date(item.at).toLocaleDateString()}</small>
          </button>)}
    </dialog>}
  </>;
}
