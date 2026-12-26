import { useEffect, useRef, useState } from 'react';
import { request } from '../api';
import { formatDateTime } from '../format';
import { privateSourcesChanged, watchPrivateSources } from '../privateWorks';
import type { UiMessage } from '../useChat';
import './saved-results.css';

type Entry = {
  id: string; revision: number; ref: number; title: string; at: string;
  invitation?: number; message_id?: string; expires_at?: string;
};

function live(item: Entry) {
  return !item.invitation || !!item.expires_at && Date.parse(item.expires_at) > Date.now();
}

function indexPath(session: string) {
  return '/v1/sessions/' + encodeURIComponent(session) + '/saved-results';
}

/** The bubble is only a shortcut. A new click must authorize the exact edition again. */
export function useInvitations(session: string | undefined, messages: UiMessage[]) {
  const [entries, set] = useState<{ session: string; data: Entry[] }>();
  const candidates = messages.filter(m => m.proactive && m.messageId && !m.recalledAt)
    .map(m => m.messageId).join(',');
  useEffect(() => {
    if (!session || !candidates) { set(undefined); return; }
    let version = 0;
    let timer: number | undefined;
    const refresh = async () => {
      const ticket = ++version;
      window.clearTimeout(timer);
      try {
        const result = await request<Entry[]>(indexPath(session) + '?invitations_only=true', {cache: 'no-store'});
        if (ticket !== version) return;
        const data = result.filter(e => e.invitation && e.message_id && live(e));
        set({session, data});
        if (data.length) {
          const end = Math.min(...data.map(i => Date.parse(i.expires_at!)));
          timer = window.setTimeout(refresh, Math.min(end - Date.now(), 2147483647));
        }
      } catch {
        if (ticket === version) set(undefined);
      }
    };
    void refresh();
    const stop = watchPrivateSources(refresh);
    const focus = () => { if (!document.hidden) void refresh(); };
    document.addEventListener('visibilitychange', focus);
    return () => {
      ++version;
      window.clearTimeout(timer);
      document.removeEventListener('visibilitychange', focus);
      stop();
    };
  }, [session, candidates]);
  return (message: UiMessage) => entries?.session === session && message.proactive && !message.recalledAt
    ? entries?.data.find(e => e.message_id === message.messageId && live(e)) : undefined;
}

export function SavedResults({ session, direct, onReply }: {
  session: string; direct?: Entry; onReply?: (messageId: string, text: string) => void;
}) {
  const ref = useRef<HTMLDialogElement>(null);
  const [open, toggle] = useState(false);
  const [items, list] = useState<Entry[]>([]);
  const [reading, show] = useState<{ item: Entry; body: string } | null>(null);
  const [confirm, ask] = useState(false);
  const [busy, pending] = useState<'reading' | 'closing' | null>(null);
  const [error, report] = useState(false);
  const version = useRef(0);
  const root = indexPath(session);

  function invalidate() {
    ++version.current;
    list([]);
    show(null);
    pending(null);
    report(true);
    ask(false);
  }

  const load = async (entry?: Entry, revoke = false) => {
    const current = ++version.current;
    pending(revoke ? 'closing' : 'reading');
    ask(false);
    report(false);
    show(null);
    try {
      if (!entry) {
        const result = await request<Entry[]>(root, { cache: 'no-store' });
        if (version.current === current) list(result.filter(live));
      } else {
        const path = root + '/' + encodeURIComponent(entry.id) + '/' + entry.revision + '/' + entry.ref;
        const grant = entry.invitation ? '?grant=' + entry.invitation : '';
        if (revoke) {
          await request(path + '/withdraw' + grant, {
            method: 'POST', headers: { 'Content-Type': 'application/json' }, body: '{}',
          });
          if (version.current === current) list(old => old.filter(i => i.id !== entry.id));
          if (entry.invitation) privateSourcesChanged();
        } else {
          const result = await request<{ body: string }>(path + grant, { cache: 'no-store' });
          if (version.current === current) {
            if (live(entry)) show({ item: entry, body: result.body });
            else invalidate();
          }
        }
      }
    } catch {
      if (version.current === current) invalidate();
    } finally {
      if (version.current === current) pending(null);
    }
  };

  useEffect(() => {
    if (!open) return;
    ref.current?.showModal();
    return () => { ++version.current; };
  }, [open]);

  useEffect(() => {
    if (!open || error || busy === 'closing' || (reading && !reading.item.invitation)) return;
    const invitations = reading ? [reading.item] : items.filter(item => item.invitation);
    if (!invitations.length && !busy) return;
    const unsubscribe = watchPrivateSources(invalidate);
    if (!invitations.length) return unsubscribe;
    let active = true;
    let checking = false;
    // Revalidate only the index. Never pull a body on a timer or in a background tab.
    const verify = async () => {
      if (document.hidden || checking) return;
      if (!invitations.every(live)) { invalidate(); return; }
      checking = true;
      try {
        const latest = await request<Entry[]>(root + '?invitations_only=true', { cache: 'no-store' });
        if (active && !invitations.every(i => latest.some(j => i.id === j.id && i.invitation === j.invitation
          && i.ref === j.ref && i.revision === j.revision && i.message_id === j.message_id && live(j)))) invalidate();
      } catch {
        if (active) invalidate();
      } finally { checking = false; }
    };
    const interval = window.setInterval(verify, 5000);
    const end = Math.min(...invitations.map(i => Date.parse(i.expires_at!)));
    const remaining = end - Date.now();
    const expiry = remaining <= 2147483647 ? window.setTimeout(invalidate, Math.max(0, remaining)) : undefined;
    document.addEventListener('visibilitychange', verify);
    return () => {
      active = false;
      unsubscribe();
      window.clearTimeout(expiry);
      window.clearInterval(interval);
      document.removeEventListener('visibilitychange', verify);
    };
  }, [open, items, reading, busy, error, root]);

  const close = () => {
    ++version.current;
    ref.current?.close();
    toggle(false);
    show(null);
    list([]);
    ask(false);
  };
  return <>
    <button type="button" className={direct ? 'button button--small saved-results__read' : 'ghost-button'}
      onClick={() => { toggle(true); void load(direct); }}>{direct ? '读这一稿' : '取阅作品'}</button>
    {open && <dialog className="saved-results" ref={ref} aria-label="本会话的定稿" onCancel={close}>
      <header><h2>本会话的定稿</h2><button type="button" className="ghost-button" onClick={close}>关闭</button></header>
      {busy ? <p role="status">{busy === 'closing' ? '正在关闭取阅…' : '读取中…'}</p>
        : error ? <p role="alert">作品或权限已变化，请重新打开。</p>
        : reading ? <>
          <h3>{reading.item.title}</h3>
          {reading.item.invitation && <small>受邀阅读 · 截止 {formatDateTime(reading.item.expires_at)}</small>}
          <pre>{reading.body}</pre>
          <footer>
            {!direct && <button className="ghost-button" onClick={() => void load()}>返回列表</button>}
            {confirm ? <>
              <span>{reading.item.invitation
                ? '关闭后无法再从这里取阅。她在考虑其他邀请时也不会再回看这次邀请的回复。'
                : '关闭后将无法再从这里取阅。'}</span>
              <button className="button button--small" onClick={() => void load(reading.item, true)}>确认关闭取阅</button>
              <button className="ghost-button" onClick={() => ask(false)}>取消</button>
            </> : <>
              <button className="ghost-button" onClick={() => ask(true)}>关闭本项取阅</button>
              {onReply && reading.item.invitation && reading.item.message_id &&
                <button className="button button--small" onClick={() => {
                  close();
                  onReply(reading.item.message_id!, reading.item.title);
                }}>回复这次邀请</button>}
            </>}
          </footer>
        </> : !items.length ? <p>还没有可取阅的定稿。</p> :
          items.map(item => <button type="button" className="saved-results__item" key={item.id} onClick={() => void load(item)}>
            {item.title}<small>{item.invitation ? '受邀阅读 · 截止 ' + formatDateTime(item.expires_at)
              : '第 ' + item.revision + ' 版 · ' + new Date(item.at).toLocaleDateString()}</small>
          </button>)}
    </dialog>}
  </>;
}
